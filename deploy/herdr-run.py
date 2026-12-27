#!/usr/bin/env python3
"""Check the shared release before dispatching an installed Herdr integration command."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

# A download older than this was left by a killed updater: the lock is held while one runs.
STALE_DOWNLOAD_SECONDS = 3600
# Submodules borrow objects from the installed release's own submodules when it has them.
BORROW_SUBMODULES = ("-c", "submodule.alternateLocation=superproject",
                     "-c", "submodule.alternateErrorStrategy=info")


def git(checkout, *args, timeout=30):
    """Run git quietly: its progress must not reach the stderr of the command being dispatched."""
    result = subprocess.run(
        ["git", "-C", str(checkout), *args], text=True, timeout=timeout, capture_output=True,
        stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if result.returncode:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise ValueError(f"git {args[0]} exited {result.returncode}: {detail}")
    return result.stdout.strip()


def remove_stale_downloads(deploy, now):
    for directory in deploy.glob(".download-*"):
        try:
            if now - directory.lstat().st_mtime > STALE_DOWNLOAD_SECONDS:
                shutil.rmtree(directory)
        except OSError:
            pass


def download(deploy, app, origin, revision, release):
    """Stage `revision` beside the installed release, fetching only what that release lacks."""
    with tempfile.TemporaryDirectory(prefix=".download-", dir=deploy) as directory:
        staged = Path(directory) / "checkout"
        git(deploy, "clone", "--quiet", "--no-checkout", "--single-branch", "--branch", "main",
            "--reference-if-able", str(app.resolve()), "--", origin, str(staged), timeout=120)
        git(staged, "checkout", "--quiet", "--detach", revision)
        git(staged, *BORROW_SUBMODULES, "submodule", "--quiet", "update", "--init", "--recursive",
            timeout=120)
        # Copy the borrowed objects in, so deleting an old release never breaks this one.
        dissociate = 'git repack -a -d -q && rm -f "$(git rev-parse --git-path objects/info/alternates)"'
        git(staged, "submodule", "--quiet", "foreach", "--recursive", dissociate, timeout=120)
        git(staged, "repack", "-a", "-d", "-q", timeout=120)
        (staged / ".git/objects/info/alternates").unlink(missing_ok=True)
        staged.rename(release)


def record_failure(failed, revision, error, now):
    """Keep the failed update where `herdr-host.py check` reads it. True when it is new."""
    try:
        previous = json.loads(failed.read_text())
    except (OSError, ValueError):
        previous = None
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    same = isinstance(previous, dict) and (previous.get("revision"), previous.get("error")) == (revision, error)
    record = {"revision": revision, "error": error,
              "first_failed": previous.get("first_failed", stamp) if same else stamp, "last_failed": stamp}
    with tempfile.NamedTemporaryFile("w", prefix=".update-failed.", dir=failed.parent, delete=False) as staged:
        json.dump(record, staged)
        staged.write("\n")
    os.replace(staged.name, failed)
    return not same


def main_revision(app):
    remote = git(app, "ls-remote", "--exit-code", "origin", "refs/heads/main", timeout=8)
    revision, ref = remote.split()
    if ref != "refs/heads/main" or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
        raise ValueError("Invalid main revision from origin")
    return revision


def step(name, script, *args):
    """Run one of the release's scripts. Its last stderr line is the reason in the failure record."""
    result = subprocess.run([sys.executable, script, *args], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False)
    if result.returncode:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise ValueError(f"{name} exited {result.returncode}: {detail}")


def install_revision(deploy, app, revision, restart):
    if git(app, "rev-parse", "HEAD") != revision:
        release = deploy / ("app-" + revision)
        origin = git(app, "remote", "get-url", "origin")
        if not release.exists():
            download(deploy, app, origin, revision, release)
        if git(release, "rev-parse", "HEAD") != revision:
            raise ValueError("Versioned checkout has an unexpected revision")
        if sys.platform.startswith("linux") and subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "telegram-control.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        ).returncode == 0:
            restart.touch()
        if sys.platform == "darwin" and (
            Path.home() / "Library/LaunchAgents/local.telegram-control-mac-bot.plist"
        ).is_file():
            # A Mac bot's long-running workers reload when they are idle.
            restart.touch()
        step(f"install of {revision}", str(release / "deploy/herdr-host.py"), "install")
    if restart.exists():
        step("restart request", str(app / "telegram_control.py"), "request-restart",
             "--reason", "Apply updated Herdr integration")
        restart.unlink()


def refresh(deploy):
    """Install origin's main when it moved. Raises for a failure not yet reported."""
    app = deploy / "app"
    with (deploy / ".update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        remove_stale_downloads(deploy, time.time())
        checked = deploy / ".last-update-check"
        restart = deploy / ".receiver-reload-pending"
        if checked.exists() and not restart.exists() and 0 <= time.time() - checked.stat().st_mtime < 300:
            return
        # A failed check waits out the same five minutes instead of retrying on every call.
        checked.touch()
        failed = deploy / ".update-failed"
        revision = None
        try:
            revision = main_revision(app)
            install_revision(deploy, app, revision, restart)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            # The same failure is retried every five minutes; its reason is printed once.
            if record_failure(failed, revision, str(exc), time.time()):
                raise
            return
        failed.unlink(missing_ok=True)


HOMEBREW_BIN = Path("/opt/homebrew/bin")


def launch_path(path, home):
    """PATH with ~/.local/bin first, where hc, gate, desk and the launchers live.

    A Herdr terminal inherits the hc server's environment, which is whatever its
    starter had: a server started over a non-login ssh has no ~/.local/bin, and
    one started by launchd has no Homebrew, so no node or gh. Homebrew goes last:
    it adds the commands that are missing and changes none that already resolve.
    """
    local_bin = str(home / ".local/bin")
    rest = [p for p in path.split(os.pathsep) if p and p != local_bin]
    if str(HOMEBREW_BIN) not in rest and HOMEBREW_BIN.is_dir():
        rest.append(str(HOMEBREW_BIN))
    return os.pathsep.join([local_bin, *rest])


def main():
    # Everything this dispatches, including the agents Herdr templates start, runs with it.
    os.environ["PATH"] = launch_path(os.environ.get("PATH", os.defpath), Path.home())
    # Launchers call this script through the stable app symlink.
    deploy = Path(__file__).absolute().parents[2]
    # A stopped job (a timer's timeout, say) unwinds, so its download directory is removed.
    previous = signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(128 + signum))
    try:
        refresh(deploy)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Herdr update check failed. Using the installed release. {exc}", file=sys.stderr)
    finally:
        signal.signal(signal.SIGTERM, previous)
    app = deploy / "app"
    name = sys.argv[1]
    if name in ("herdr-show", "herdr-spawn", "herdr-tree", "herdr-resume"):
        command = [str(app / "skills/herdr-session/scripts" / name)]
    elif name in ("claude", "codex", "account"):
        # Herdr launches use the workspace's ai-accounts profile, as `ai-accounts run` would.
        sys.path.insert(0, str(app))
        import ai_accounts
        import herdr_accounts
        if name == "account" and sys.argv[2:3] == ["--check"] and sys.argv[3:4] in (["claude"], ["codex"]) \
                and len(sys.argv) == 5:
            # herdr-spawn asks before starting a terminal: the same answer exec would give.
            try:
                herdr_accounts.check_launch(sys.argv[3], Path(sys.argv[4]), {
                    k: v for k, v in os.environ.items() if k != herdr_accounts.PINNED_HOME})
            except (ai_accounts.AccountError, ValueError, OSError) as exc:
                raise SystemExit(f"Herdr: launch refused: {exc}")
            raise SystemExit(0)
        if name == "codex":
            provider, command = "codex", [str(app / "deploy/codex-herdr"), *sys.argv[2:]]
        elif name == "claude":
            provider = "claude"
            command = [str(Path.home() / ".local/share/herdr-tools/bin/claude"), *sys.argv[2:]]
        elif sys.argv[2:3] in (["claude"], ["codex"]) and sys.argv[3:]:
            provider, command = sys.argv[2], sys.argv[3:]
        else:
            raise ValueError("usage: herdr-account claude|codex COMMAND...")
        try:
            command, environment = herdr_accounts.bound_launch(
                provider, command, os.environ, carry_pin=name == "account" and provider == "claude",
            )
            read_root = environment.pop(herdr_accounts.ALLOW_READ_ENV, None)
            if provider == "claude":
                command = herdr_accounts.unattended_claude(command, read_root)
        except (ai_accounts.AccountError, ValueError, OSError) as exc:
            raise SystemExit(f"Herdr: launch refused: {exc}")
        os.execvpe(command[0], command, environment)
    elif name in ("herdr-telegram", "relay-helper", "handler"):
        entry = app / ("on_message.py" if name == "handler" else "herdr_telegram.py")
        if name == "herdr-telegram" and (deploy / "mac-relay-entry.py").is_file():
            entry = deploy / "mac-relay-entry.py"
        command = [sys.executable, str(entry)]
        # Only the immediately dispatched script skips its own direct-entry check.
        os.environ["HERDR_DISPATCHED_SCRIPT"] = str(entry.resolve())
    else:
        raise ValueError("Unknown installed Herdr command")
    os.execv(command[0], command + sys.argv[2:])


if __name__ == "__main__":
    main()

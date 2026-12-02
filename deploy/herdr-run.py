#!/usr/bin/env python3
"""Check the shared release before dispatching an installed Herdr integration command."""
import fcntl
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time


def git(checkout, *args, timeout=30):
    return subprocess.check_output(
        ["git", "-C", str(checkout), *args], text=True, timeout=timeout,
        stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    ).strip()


def hold_reason(deploy):
    """Return why updates are held on this host, or None when they are not."""
    try:
        fd = os.open(deploy / ".hold-updates", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        # The file only stops updates, so anything odd at that path still holds.
        return "the hold file is not a readable regular file"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "the hold file is not a readable regular file"
        text = os.read(fd, 1024).decode("utf-8", "replace")
    except OSError:
        return "the hold file is not a readable regular file"
    finally:
        os.close(fd)
    return (text.splitlines() or [""])[0].strip() or "no reason given"


def refresh(deploy):
    # A held host skips the lock, so it never waits on an update in progress.
    if hold_reason(deploy) is None and update(deploy):
        return
    print("Herdr updates are on hold on this host. See: herdr-host.py hold-status", file=sys.stderr)


def update(deploy):
    """Install a newer main unless a hold appeared while waiting for the lock."""
    app = deploy / "app"
    with (deploy / ".update.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Rechecked under the lock: once `herdr-host.py hold` returns, no update can start.
        if hold_reason(deploy) is not None:
            return False
        checked = deploy / ".last-update-check"
        restart = deploy / ".receiver-reload-pending"
        if checked.exists() and not restart.exists() and 0 <= time.time() - checked.stat().st_mtime < 300:
            return True
        remote = git(app, "ls-remote", "--exit-code", "origin", "refs/heads/main", timeout=8)
        revision, ref = remote.split()
        if ref != "refs/heads/main" or len(revision) != 40 or any(c not in "0123456789abcdef" for c in revision):
            raise ValueError("Invalid main revision from origin")
        if git(app, "rev-parse", "HEAD") != revision:
            release = deploy / ("app-" + revision)
            origin = git(app, "remote", "get-url", "origin")
            if not release.exists():
                with tempfile.TemporaryDirectory(prefix=".download-", dir=deploy) as directory:
                    staged = Path(directory) / "checkout"
                    git(deploy, "clone", "--quiet", "--no-checkout", "--single-branch",
                        "--branch", "main", "--", origin, str(staged), timeout=120)
                    git(staged, "checkout", "--quiet", "--detach", revision)
                    git(staged, "submodule", "update", "--init", "--recursive", timeout=120)
                    staged.rename(release)
            if git(release, "rev-parse", "HEAD") != revision:
                raise ValueError("Versioned checkout has an unexpected revision")
            if sys.platform.startswith("linux") and subprocess.run(
                ["systemctl", "--user", "is-active", "--quiet", "telegram-control.service"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            ).returncode == 0:
                restart.touch()
            subprocess.run([sys.executable, str(release / "deploy/herdr-host.py"), "install"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
        if restart.exists():
            subprocess.run([sys.executable, str(app / "telegram_control.py"), "request-restart",
                            "--reason", "Apply updated Herdr integration"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
            restart.unlink()
        checked.touch()
    return True


def main():
    # Launchers call this script through the stable app symlink.
    deploy = Path(__file__).absolute().parents[2]
    try:
        refresh(deploy)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Herdr update check failed. Using the installed release. {exc}", file=sys.stderr)
    app = deploy / "app"
    name = sys.argv[1]
    if name in ("herdr-show", "herdr-spawn", "herdr-tree", "herdr-resume"):
        command = [str(app / "skills/herdr-session/scripts" / name)]
    elif name in ("codex", "account"):
        # Herdr launches use the workspace's ai-accounts profile, as `ai-accounts run` would.
        sys.path.insert(0, str(app))
        import ai_accounts
        import herdr_accounts
        if name == "codex":
            provider, command = "codex", [str(app / "deploy/codex-herdr"), *sys.argv[2:]]
        elif sys.argv[2:3] in (["claude"], ["codex"]) and sys.argv[3:]:
            provider, command = sys.argv[2], sys.argv[3:]
        else:
            raise ValueError("usage: herdr-account claude|codex COMMAND...")
        try:
            command, environment = herdr_accounts.bound_launch(provider, command, os.environ)
        except (ai_accounts.AccountError, OSError) as exc:
            raise SystemExit(f"Herdr: could not apply this workspace's ai-accounts profile. {exc}")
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

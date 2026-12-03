#!/usr/bin/env python3
"""Install and verify the shared Herdr launch and Telegram handoff tools."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
WRAPPER_MARKERS = (
    b"# Keep Herdr's terminal environment",
    b"# Herdr scoped Codex launcher",
)
LOCAL_CODEX_PATHS = (
    Path("/opt/homebrew/bin/codex"),
    Path("/usr/local/bin/codex"),
    Path("/usr/bin/codex"),
)


def write_file(destination: Path, data: bytes, mode: int) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError(f"Expected a real file at {destination}")
    if destination.is_file() and destination.read_bytes() == data:
        destination.chmod(mode)
        return
    replace_file(destination, data, mode)


def replace_file(destination: Path, data: bytes, mode: int) -> None:
    """Atomically replace whatever is at destination without reading it."""
    fd, staged = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), mode)
        os.replace(staged, destination)
    finally:
        Path(staged).unlink(missing_ok=True)


def install_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() and link.resolve() == target.resolve():
        return
    if link.exists() or link.is_symlink():
        raise ValueError(f"Conflicting entry at {link}")
    link.symlink_to(os.path.relpath(target, link.parent))


def codex_path(home: Path) -> Path:
    candidates = (home / ".local/share/herdr-tools/bin/codex", *LOCAL_CODEX_PATHS)
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise ValueError("Install Codex CLI before enabling the Herdr launcher.")


def base_paths(home: Path) -> tuple[Path, Path, Path]:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or str(home / ".config"))
    data = Path(os.environ.get("XDG_DATA_HOME") or str(home / ".local/share"))
    if sys.platform == "darwin":
        bridge = home / "Library/Application Support/telegram-bridge"
    else:
        bridge = config / "telegram-bridge"
    return config, data / "telegram-control", bridge


def managed_handler_config(bridge: Path, deploy: Path) -> dict | None:
    """Recognize only the standard message handler inside a packaged release."""
    config_path = bridge / "config.json"
    if not config_path.is_file():
        return None
    config = json.loads(config_path.read_text())
    handler = Path(config.get("handler_path") or "").expanduser()
    if handler.name != "on_message.py" or handler.parent.parent != deploy:
        return None
    if handler.parent.name == "app" or re.fullmatch(r"app-[0-9a-f]{7,40}", handler.parent.name):
        return config
    return None


def verify_checkout() -> str:
    for required in ("herdr_telegram.py", "telegram_control.py", "vendor/ai-accounts"):
        if not (ROOT / required).exists():
            raise ValueError(f"Checkout is incomplete: {required}")
    if not any((ROOT / "vendor/ai-accounts").iterdir()):
        raise ValueError("Initialize the pinned ai-accounts submodule before installation.")
    result = subprocess.run(
        ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


SESSION_COMMANDS = ("herdr-show", "herdr-spawn", "herdr-tree", "herdr-resume")
ACCOUNT_BACKUP_SUFFIX = ".before-herdr-account"


def wrap_claude_template(template: Path, launcher: Path) -> None:
    """Start the host's own Claude template through herdr-account, keeping its command."""
    if not template.is_file():
        return
    text = template.read_text()
    lines = text.split("\n")
    if lines[0] != "---" or "---" not in lines[1:]:
        raise ValueError(f"Unexpected Herdr template format in {template}")
    end = lines.index("---", 1)
    index = next((i for i in range(1, end) if lines[i].startswith("command: ")), None)
    if index is None:
        raise ValueError(f"No command in the Herdr template {template}")
    if f"{launcher} claude " in lines[index]:
        return
    if re.search(r"[\s'\"#:]", str(launcher)) or lines[index][len("command: "):].startswith(("'", '"')):
        raise ValueError(f"Add {launcher} claude to the command in {template} by hand.")
    lines[index] = f"command: {launcher} claude {lines[index][len('command: '):]}"
    backup = template.with_name(template.name + ACCOUNT_BACKUP_SUFFIX)
    if not backup.exists():
        write_file(backup, text.encode(), 0o644)
    write_file(template, "\n".join(lines).encode(), 0o644)
HISTORY_SERVICE = "herdr-session-history"


def install(home: Path) -> dict:
    config, deploy, bridge = base_paths(home)
    revision = verify_checkout()
    binary = home / ".local/bin"
    codex = codex_path(home)
    help_text = subprocess.check_output([str(codex), "--help"], text=True)
    if "--no-daemon" not in help_text:
        raise ValueError(f"{codex} needs a Codex release with --no-daemon.")
    wrapper = binary / "codex"
    if wrapper.is_symlink() or (wrapper.is_file() and not any(
        marker in wrapper.read_bytes() for marker in WRAPPER_MARKERS
    )):
        raise ValueError(f"Review the existing custom Codex launcher at {wrapper}.")

    app = deploy / "app"
    if app.exists() and not app.is_symlink() and app.resolve() != ROOT:
        raise ValueError(f"{app} is a real installation. Move it to a versioned release first.")
    for name in SESSION_COMMANDS:
        link = binary / name
        target = home / ".agents/skills/herdr-session/scripts" / name
        if (link.exists() or link.is_symlink()) and link.resolve() != target.resolve():
            raise ValueError(f"Conflicting launcher link at {link}")
    for name in ("herdr-session", "herdr-telegram-handoff"):
        destination = home / ".agents/skills" / name
        if destination.is_symlink():
            raise ValueError(f"Expected a shared skill directory at {destination}")
        link = home / ".claude/skills" / name
        if (link.exists() or link.is_symlink()) and link.resolve() != destination.resolve():
            raise ValueError(f"Conflicting Claude skill link at {link}")
    deploy.mkdir(parents=True, exist_ok=True)

    def launcher(name: str) -> str:
        command = shlex.join([sys.executable, str(app / "deploy/herdr-run.py"), name])
        return f'#!/bin/sh\nexec {command} "$@"\n'

    codex_wrapper = (ROOT / "deploy/codex-herdr").read_text()
    guard = 'if [ -n "${HC_TERMINAL_ID:-}" ]; then'
    dispatch = launcher("codex").splitlines()[1]
    write_file(wrapper, codex_wrapper.replace(guard, guard + "\n    " + dispatch).encode(), 0o755)
    template = (ROOT / "deploy/herdr-codex-template.md").read_text()
    write_file(
        config / "herdr-core/templates/codex.md",
        template.replace("{{CODEX_COMMAND}}", str(wrapper)).encode(),
        0o644,
    )

    for role, description in (("review", "Read-only Codex review"), ("writer", "Codex in a feature worktree")):
        role_template = template.replace("{{CODEX_COMMAND}}", f"{wrapper} --herdr-{role}")
        role_template = role_template.replace("Codex in a Herdr terminal", description)
        write_file(config / f"herdr-core/templates/codex-{role}.md", role_template.encode(), 0o644)

    guides = home / ".agents/skills"
    for name in ("herdr-session", "herdr-telegram-handoff"):
        source = ROOT / "skills" / name
        destination = guides / name
        content = (source / "SKILL.md").read_text()
        if name == "herdr-telegram-handoff":
            content = content.replace(
                '/usr/bin/python3 "{{TELEGRAM_CONTROL_ROOT}}/herdr_telegram.py"',
                "herdr-telegram",
            )
        write_file(destination / "SKILL.md", content.encode(), 0o644)
        install_link(home / ".claude/skills" / name, destination)
    for name in SESSION_COMMANDS:
        relative = Path("herdr-session/scripts") / name
        write_file(guides / relative, launcher(name).encode(), 0o755)
        install_link(binary / name, guides / relative)

    write_file(binary / "herdr-telegram", launcher("herdr-telegram").encode(), 0o755)
    write_file(binary / "herdr-account", launcher("account").encode(), 0o755)
    wrap_claude_template(config / "herdr-core/templates/claude.md", binary / "herdr-account")
    # Keep the app link stable because peers store an absolute callback path.
    if app.resolve() != ROOT:
        with tempfile.TemporaryDirectory(prefix=".app-", dir=deploy) as temporary:
            staged_link = Path(temporary) / "app"
            staged_link.symlink_to(ROOT, target_is_directory=True)
            os.replace(staged_link, app)

    subprocess.run([sys.executable, str(ROOT / "deploy/resource-gate.py"), "install"],
                   env={**os.environ, "HOME": str(home)}, stdout=subprocess.DEVNULL, check=True)

    settings = managed_handler_config(bridge, deploy)
    stable_handler = app / "on_message.py"
    if settings is not None and settings["handler_path"] != str(stable_handler):
        settings["handler_path"] = str(stable_handler)
        write_file(bridge / "config.json", (json.dumps(settings, indent=2) + "\n").encode(), 0o600)
    return {**check(host=home), "revision": revision}


def enable_history(home: Path) -> dict:
    config, deploy, _ = base_paths(home)
    recorder = deploy / "app/herdr_history.py"
    if not recorder.is_file():
        raise ValueError("Install the shared Herdr tools before enabling session history.")
    command = [sys.executable, str(recorder), "--watch"]
    if sys.platform == "darwin":
        import plistlib

        label = "local." + HISTORY_SERVICE
        plist = home / "Library/LaunchAgents" / (label + ".plist")
        write_file(plist, plistlib.dumps({
            "Label": label, "ProgramArguments": command, "KeepAlive": True,
            "ThrottleInterval": 5,
            "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
        }), 0o644)
        domain = f"gui/{os.getuid()}"
        if subprocess.run(["launchctl", "print", f"{domain}/{label}"],
                          capture_output=True).returncode:
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    elif sys.platform.startswith("linux"):
        unit = HISTORY_SERVICE + ".service"
        line = " ".join(json.dumps(arg.replace("%", "%%").replace("$", "$$"), ensure_ascii=False)
                        for arg in command)
        write_file(config / "systemd/user" / unit, (
            "[Unit]\nDescription=Record local Herdr conversation IDs and tab placement\n\n"
            f"[Service]\nExecStart={line}\nRestart=always\nRestartSec=5\n\n"
            "[Install]\nWantedBy=default.target\n"
        ).encode(), 0o644)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", unit], check=True)
    else:
        raise ValueError("Session history service setup supports macOS and Linux.")
    return check(home)


def check(host: Path) -> dict:
    _, deploy, bridge = base_paths(host)
    settings = bridge / "herdr-relay.json"
    relay = json.loads(settings.read_text()) if settings.is_file() else {}
    if not isinstance(relay, dict):
        raise ValueError("Herdr relay settings must be a JSON object.")
    local_bin = host / ".local/bin"
    tools = {
        name: (local_bin / name).is_file() and os.access(local_bin / name, os.X_OK)
        for name in ("hc", *SESSION_COMMANDS, "herdr-telegram", "herdr-account", "codex", "gate")
    }
    app = deploy / "app"
    info = {"checkout": str(app.resolve()), "tools": tools}
    if (app / "herdr_telegram.py").is_file():
        revision = subprocess.run(
            ["git", "-C", str(app), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        )
        info["revision"] = revision.stdout.strip()
    else:
        tools["checkout"] = False
    settings = managed_handler_config(bridge, deploy)
    if settings is not None:
        handler = Path(settings["handler_path"])
        info["incoming_handler"] = str(handler)
        tools["incoming_handler"] = handler == app / "on_message.py" and handler.is_file()
    if relay.get("hub"):
        info["hub"] = relay["hub"]
    if relay.get("peers"):
        info["peers"] = sorted(relay["peers"])
    return info


HOLD_FILE = ".hold-updates"
RELOAD_PENDING = ".receiver-reload-pending"
LOCK_TIMEOUT = 300
FULL_REVISION = re.compile(r"[0-9a-f]{40}")


def hold_reason(deploy: Path) -> str | None:
    """Return why updates are held on this host, or None. A copy of herdr-run.py's reader."""
    try:
        fd = os.open(deploy / HOLD_FILE, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        return "the hold file is not a readable regular file"
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "the hold file is not a readable regular file"
        text = os.read(fd, 1024).decode("utf-8", "replace")
    except OSError:
        return "the hold file is not a readable regular file"
    finally:
        os.close(fd)
    return first_line(text)


def first_line(text: str) -> str:
    return (text.splitlines() or [""])[0].strip() or "no reason given"


@contextlib.contextmanager
def update_lock(deploy: Path):
    """Wait for any launcher update in progress, then keep new ones out."""
    with (deploy / ".update.lock").open("a") as lock:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("An update is still running on this host. "
                                     "Nothing was changed. Try again in a few minutes.")
                time.sleep(0.2)
        yield


def installed_launcher(home: Path) -> tuple[Path, str]:
    """Return the directory the installed launchers update, which may differ from base_paths,
    and the Python they run."""
    launcher = home / ".local/bin/herdr-telegram"
    try:
        words = shlex.split(launcher.read_text().splitlines()[1])
    except (OSError, UnicodeDecodeError, IndexError, ValueError):
        words = []
    script = Path(words[2]) if len(words) > 2 and words[0] == "exec" else Path()
    if not (script.is_absolute() and script.parts[-3:] == ("app", "deploy", "herdr-run.py")):
        raise ValueError(f"No installed Herdr launcher found at {launcher}. Nothing was changed.")
    if not script.is_file():
        raise ValueError(f"The Herdr launcher at {launcher} points to {script}, which is missing. "
                         "Nothing was changed.")
    return script.parents[2], words[1]


def hold_status(home: Path) -> dict:
    """Show the installed release and whether this host's updates are on hold."""
    deploy, _ = installed_launcher(home)
    release_path = (deploy / "app").resolve()
    revision = None
    if release_path.is_dir():
        try:
            result = subprocess.run(["git", "-C", str(release_path), "rev-parse", "HEAD"],
                                    capture_output=True, text=True, check=False, timeout=30)
            revision = result.stdout.strip() if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError):
            pass
    reason = hold_reason(deploy)
    info = {
        "release": str(release_path),
        "revision": revision,
        "held": reason is not None,
        "hold_file": str(deploy / HOLD_FILE),
        "receiver_reload_pending": (deploy / RELOAD_PENDING).exists(),
    }
    if reason is not None:
        info["reason"] = reason
        info["note"] = ("A receiver restart submitted before the hold still runs "
                        "when its work drains.")
    return info


def hold(home: Path, reason: str) -> dict:
    deploy, python = installed_launcher(home)
    reason = reason.strip()
    with update_lock(deploy):
        # A hold now would keep the receiver on its old code under the new release.
        if (deploy / RELOAD_PENDING).exists():
            raise ValueError(
                "A receiver reload is pending on this host. Nothing was changed. Run any Herdr "
                "command so the launcher submits the restart. The command also installs the "
                'current main. If it prints "Herdr update check failed", fix that first. Then '
                "check that hold-status shows receiver_reload_pending: false and run hold again. "
                "On a host that is already held, a Herdr command cannot clear the file. Release "
                "the host first. As an operator fallback, run "
                + shlex.join([python, str(deploy / "app/telegram_control.py"), "request-restart",
                              "--reason", "Apply updated Herdr integration"])
                + f'. Only if it prints "Restart queued.", delete {deploy / RELOAD_PENDING}.')
        replace_file(deploy / HOLD_FILE, (reason + "\n").encode(), 0o644)
    return {"held": True, "reason": first_line(reason), "hold_file": str(deploy / HOLD_FILE)}


def origin_revision(checkout: Path | str, branch: str) -> str:
    """Return the revision of a branch on origin, running git as the launcher's git() does."""
    ref = "refs/heads/" + branch
    try:
        result = subprocess.run(["git", "-C", str(checkout), "ls-remote", "--exit-code",
                                 "origin", ref],
                                capture_output=True, text=True, check=False, timeout=30,
                                stdin=subprocess.DEVNULL,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except subprocess.TimeoutExpired:
        cause = "git timed out after 30 s"
    except FileNotFoundError:
        cause = "git was not found"
    except (OSError, subprocess.SubprocessError) as exc:
        cause = type(exc).__name__
    else:
        if result.returncode == 2:
            cause = "no such branch on origin"
        elif result.returncode != 0:
            lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
            errors = [line for line in lines if line.startswith(("fatal:", "error:"))]
            cause = ((errors or lines)[0][:300] if lines
                     else f"git ls-remote exited with code {result.returncode}")
        else:
            matches = [fields[0] for fields in map(str.split, result.stdout.splitlines())
                       if len(fields) == 2 and fields[1] == ref]
            if len(matches) == 1 and FULL_REVISION.fullmatch(matches[0]):
                return matches[0]
            cause = "unexpected git ls-remote output"
    raise ValueError(f"Could not read {branch} on origin ({cause}).")


def release(home: Path, verified: str | None = None) -> dict:
    deploy, _ = installed_launcher(home)
    with update_lock(deploy):
        if verified is not None or hold_reason(deploy) is not None:
            if verified is None:
                raise ValueError("This host is on hold. Nothing was changed. Run release "
                                 "--verified <sha> with the main revision you checked on the canary.")
            try:
                remote = origin_revision(deploy / "app", "main")
            except ValueError as exc:
                raise ValueError(f"{exc} Nothing was changed.") from None
            if remote != verified:
                raise ValueError(
                    f"main on origin is {remote}, not the verified {verified}. Nothing was "
                    f"changed. {remote} may be a newer merge, or {verified} may be the wrong "
                    "revision, such as a pull request head instead of its merge commit. "
                    f"Check {remote} on the canary, then release with --verified {remote}.")
        # Clearing the check time makes the next launcher use fetch main right away.
        # The hold goes last, so a failure leaves the host held.
        for name in (".last-update-check", HOLD_FILE):
            (deploy / name).unlink(missing_ok=True)
    return {"held": False, "hold_file": str(deploy / HOLD_FILE)}


def full_revision(text: str) -> str:
    if not FULL_REVISION.fullmatch(text):
        raise argparse.ArgumentTypeError("expected a full 40-character lowercase commit sha")
    return text


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "check", "enable-history",
                                            "hold", "release", "hold-status"])
    parser.add_argument("reason", nargs="?",
                        help="With hold, why this host's automatic updates are paused.")
    parser.add_argument("--home", type=Path, default=Path.home(),
                        help="Account directory used for installation and test environments.")
    parser.add_argument("--compare-branch", metavar="BRANCH",
                        help="With check, compare the installed revision to this branch on origin.")
    parser.add_argument("--verified", metavar="SHA", type=full_revision,
                        help="With release, the main revision checked on the canary. A held host "
                             "needs it, and release refuses if main on origin is anything else.")
    args = parser.parse_args()
    if args.compare_branch and args.command != "check":
        parser.error("--compare-branch requires check")
    if args.verified and args.command != "release":
        parser.error("--verified requires release")
    if args.command == "hold" and not (args.reason and args.reason.strip()):
        parser.error("hold requires a reason")
    if args.command != "hold" and args.reason is not None:
        parser.error("only hold takes a reason")
    try:
        if args.command == "hold":
            result = hold(args.home, args.reason)
        elif args.command == "release":
            result = release(args.home, args.verified)
        else:
            action = {"install": install, "check": check, "enable-history": enable_history,
                      "hold-status": hold_status}
            result = action[args.command](args.home)
        if args.compare_branch:
            remote = origin_revision(result["checkout"], args.compare_branch)
            result["remote_revision"] = remote
            result["matches_remote"] = result.get("revision") == remote
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))
    if not all(result.get("tools", {}).values()):
        return 1
    return 2 if result.get("matches_remote") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())

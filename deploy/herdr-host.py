#!/usr/bin/env python3
"""Install and verify the shared Herdr launch and Telegram handoff tools."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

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


def write_file(destination: Path, data: bytes, mode: int, *, replace_link: bool = False) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() and not replace_link:
        raise ValueError(f"Expected a real file at {destination}")
    if not destination.is_symlink() and destination.is_file() and destination.read_bytes() == data:
        destination.chmod(mode)
        return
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


def template_command(argv: list[str]) -> str:
    """A Herdr template command line: Herdr passes it raw to sh -c, unquoted by YAML.

    Unsafe characters are backslash-escaped instead of quoted, so the value never
    starts with a quote and reads the same as a YAML plain scalar and as a shell line.
    """
    words = []
    for word in argv:
        if not word or re.search(r"[\x00-\x1f\x7f]", word):
            raise ValueError(f"Cannot put {word!r} in a Herdr template command.")
        words.append(re.sub(r"([^\w@%+=:,./-])", r"\\\1", word))
    return " ".join(words)


HISTORY_SERVICE = "herdr-session-history"


def claude_launcher(home: Path) -> str:
    """What ~/.local/bin/claude is: missing, managed, legacy, native or custom.

    legacy is the old link to the CLI under herdr-tools, which install replaces.
    native is the link Claude's own installer keeps to ~/.local/share/claude/versions.
    """
    wrapper = home / ".local/bin/claude"
    cli = home / ".local/share/herdr-tools/bin/claude"
    if wrapper.is_symlink():
        # The raw target is compared as written: tidying it (a trailing slash, `missing/..`)
        # can make a link that does not run look like one that does.
        raw = os.readlink(wrapper)

        def written_as(target: Path) -> bool:
            return raw in (str(target), os.path.relpath(target, wrapper.parent))

        if written_as(cli):
            return "legacy"
        # Only the installer's own shape: one link, written straight to a version that runs.
        version = home / ".local/share/claude/versions" / os.path.basename(raw)
        # No folder on the way may be a link either: the file that runs is the one named.
        real = Path(os.path.realpath(home)) / ".local/share/claude/versions" / os.path.basename(raw)
        native = (written_as(version) and Path(os.path.realpath(version)) == real
                  and version.is_file() and os.access(wrapper, os.X_OK))
        return "native" if native else "custom"
    if not wrapper.exists():
        return "missing"
    try:
        managed = wrapper.is_file() and b"# Herdr managed Claude launcher" in wrapper.read_bytes()
    except OSError:
        managed = False
    return "managed" if managed else "custom"


def account_routing(home: Path, config: Path) -> str:
    """The account routing this host has configured, as a path to show, or ""."""
    # Either place counts: a launch may run with another XDG_CONFIG_HOME than this install.
    for policy in (config / "desk/accounts.json", home / ".config/desk/accounts.json"):
        if policy.exists():
            return str(policy)
    # ai-accounts keeps profiles under ~/.config whatever XDG_CONFIG_HOME says.
    profiles = home / ".config/ai-accounts/accounts"
    if profiles.is_dir() and any(entry.is_dir() for entry in profiles.iterdir()):
        return str(profiles)
    return ""


def update_failure(deploy: Path) -> dict | None:
    """The failed self-update deploy/herdr-run.py recorded, if the last one failed."""
    try:
        record = json.loads((deploy / ".update-failed").read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return {"error": "unreadable .update-failed"}
    return record if isinstance(record, dict) else {"error": "unreadable .update-failed"}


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

    claude_wrapper = binary / "claude"
    claude_cli = home / ".local/share/herdr-tools/bin/claude"
    claude_kind = claude_launcher(home)
    if claude_kind == "custom":
        raise ValueError(f"Review the existing custom Claude launcher at {claude_wrapper}.")
    routing = account_routing(home, config)
    if claude_kind == "native" and routing:
        # A bare `claude` would start the native CLI without the account check.
        raise ValueError(
            f"{claude_wrapper} is the link of Claude's native installer, and this host routes "
            f"accounts ({routing}). Replace the link with the managed launcher: install Claude "
            f"at {claude_cli}, move the link away, then run install again."
        )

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
    claude_dispatch = launcher("claude").splitlines()[1]
    claude_script = (
        '#!/bin/sh\n# Herdr managed Claude launcher\n'
        'if [ -n "${HC_TERMINAL_ID:-}" ]; then\n    ' + claude_dispatch + '\nfi\n'
        + 'exec ' + shlex.quote(str(claude_cli)) + ' "$@"\n'
    )
    # Claude's native installer owns its link and makes it again at each Claude update.
    if claude_kind != "native":
        # Replace only the known old CLI link, without touching its target.
        write_file(claude_wrapper, claude_script.encode(), 0o755, replace_link=claude_kind == "legacy")
    template = (ROOT / "deploy/herdr-codex-template.md").read_text()
    write_file(
        config / "herdr-core/templates/codex.md",
        template.replace("{{CODEX_COMMAND}}", template_command([str(wrapper)])).encode(),
        0o644,
    )

    for role, description in (("review", "Read-only Codex review"), ("writer", "Codex in a feature worktree")):
        role_template = template.replace("{{CODEX_COMMAND}}", template_command([str(wrapper), f"--herdr-{role}"]))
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

SKILL_DIRECTORIES = (".agents/skills", ".claude/skills")


def skill_findings(home: Path) -> dict:
    """Report installed skills that are broken or belong to the legacy model.

    Read-only, and never raises: a finding is reported, not enforced.
    """
    unrendered, legacy = [], set()
    for relative in SKILL_DIRECTORIES:
        folder = home / relative
        try:
            entries = sorted(folder.iterdir()) if folder.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith("telegram-") and name != "herdr-telegram-handoff":
                legacy.add(name)
            skill = entry / "SKILL.md"
            try:
                if "{{" in skill.read_text(errors="replace"):
                    unrendered.append(str(Path("~") / relative / name / "SKILL.md"))
            except OSError:
                continue
    return {
        "ok": not unrendered and not legacy,
        "unrendered_skills": unrendered,
        "legacy_skills": sorted(legacy),
    }


def terminal_path(home: Path) -> dict:
    """Check whether the Core server resolves both providers through the installed wrappers.

    An unreachable server is reported unchecked.
    """
    local_bin = str(home / ".local/bin")
    hc = home / ".local/bin/hc"
    if not (hc.is_file() and os.access(hc, os.X_OK)):
        return {"ok": True, "checked": False}
    try:
        # hc exec runs in the server's environment, not the caller's.
        command = 'printf "%s\\n" "$PATH" "$(command -v claude)" "$(command -v codex)"'
        result = subprocess.run([str(hc), "exec", "--", "sh", "-c", command], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return {"ok": True, "checked": False}
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 3:
        return {"ok": True, "checked": False}
    path, claude, codex = lines
    providers = {"claude": claude, "codex": codex}
    return {"ok": all(value == str(Path(local_bin) / provider) for provider, value in providers.items()),
            "checked": True, "local_bin": local_bin, "server_path": path, "providers": providers}


def check(host: Path) -> dict:
    _, deploy, bridge = base_paths(host)
    settings = bridge / "herdr-relay.json"
    relay = json.loads(settings.read_text()) if settings.is_file() else {}
    if not isinstance(relay, dict):
        raise ValueError("Herdr relay settings must be a JSON object.")
    local_bin = host / ".local/bin"
    tools = {
        name: (local_bin / name).is_file() and os.access(local_bin / name, os.X_OK)
        for name in ("hc", *SESSION_COMMANDS, "herdr-telegram", "herdr-account", "claude", "codex", "gate")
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
    info["claude_launcher"] = claude_launcher(host)
    failure = update_failure(deploy)
    if failure:
        info["update_failed"] = failure
    info["skills"] = skill_findings(host)
    info["terminal_path"] = terminal_path(host)
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["install", "check", "enable-history"])
    parser.add_argument("--home", type=Path, default=Path.home(),
                        help="Account directory used for installation and test environments.")
    parser.add_argument("--compare-branch", metavar="BRANCH",
                        help="With check, compare the installed revision to this branch on origin.")
    args = parser.parse_args()
    if args.compare_branch and args.command != "check":
        parser.error("--compare-branch requires check")
    try:
        action = {"install": install, "check": check, "enable-history": enable_history}
        result = action[args.command](args.home)
        if args.compare_branch:
            branch = "refs/heads/" + args.compare_branch
            output = subprocess.check_output(
                ["git", "-C", result["checkout"], "ls-remote", "--exit-code", "origin", branch],
                text=True, timeout=30,
            )
            matches = [line.split()[0] for line in output.splitlines()
                       if line.split()[1] == branch]
            if len(matches) != 1:
                raise ValueError(f"Could not resolve branch {args.compare_branch}.")
            result["remote_revision"] = matches[0]
            result["matches_remote"] = result.get("revision") == matches[0]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))
    if not all(result["tools"].values()):
        return 1
    if result.get("matches_remote") is False:
        return 2
    # Skill and PATH findings fail only the check itself: install and enable-history
    # report them but still succeed, so the self-updater is never blocked.
    if args.command == "check" and not result.get("skills", {}).get("ok", True):
        print("Skill problems: " + json.dumps(
            {key: value for key, value in result["skills"].items() if key != "ok" and value}
        ), file=sys.stderr)
        return 3
    if args.command == "check" and not result.get("terminal_path", {}).get("ok", True):
        print(f"Terminals the hc server starts do not resolve both providers through "
              f"{result['terminal_path']['local_bin']}. Start the hc server with that directory "
              "first on PATH.", file=sys.stderr)
        return 4
    if args.command == "check" and result.get("update_failed"):
        print("The last self-update failed: " + json.dumps(result["update_failed"]), file=sys.stderr)
        return 5
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

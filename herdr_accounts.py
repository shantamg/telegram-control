"""Apply a workspace's ai-accounts binding to a Claude or Codex launch from Herdr."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Mapping

import ai_accounts

# herdr-resume sets this to the provider home a conversation was recorded in
# ("" for the CLI default), so a resume reopens it where it lives even when the
# directory's binding has changed since.
PINNED_HOME = "HERDR_AGENT_HOME"
ALLOW_READ_ENV = "HERDR_AGENT_ALLOW_READ"
CODEX_ROLE_FLAGS = ("--herdr-review", "--herdr-writer")
# Herdr sessions run unattended. Claude Code's "Teach auto mode about your
# environment?" dialog (the bundled auto-mode-setup skill, 2.1.337) waits for a
# person without telling Herdr, so hc send is lost in it, and it offers to scan
# shell history. Its gate reads skillOverrides from the merged settings, which
# --settings joins as one more source.
CLAUDE_SETTINGS = '{"skillOverrides":{"auto-mode-setup":"off"}}'
CLAUDE_EXECUTABLES = ("claude", "claude.exe")


def scoped_read_root(provider: str, value: str | None) -> str | None:
    if value is None:
        return None
    if provider != "claude":
        raise ValueError("--allow-read is for Claude only")
    root = Path(value)
    if (not root.is_absolute() or root == Path("/")
            or re.search(r"[\x00-\x1f\x7f*?\[\]{}()\\]", value)
            or str(root.resolve()) != value or not (root / "DESK.md").is_file()):
        raise ValueError("--allow-read needs a canonical desk directory without permission-pattern characters")
    return value


def unattended_claude(argv: list[str], read_root: str | None = None) -> list[str]:
    settings = CLAUDE_SETTINGS
    if read_root is not None:
        root = scoped_read_root("claude", read_root)
        scoped = json.loads(CLAUDE_SETTINGS)
        scoped["permissions"] = {"allow": [f"Read(/{root}/**)"]}
        settings = json.dumps(scoped)
    if settings in argv:
        return argv
    if CLAUDE_SETTINGS in argv:
        return [settings if word == CLAUDE_SETTINGS else word for word in argv]
    for index, word in enumerate(argv):
        if Path(word).name in CLAUDE_EXECUTABLES:
            return [*argv[:index + 1], "--settings", settings, *argv[index + 1:]]
    if read_root is not None:
        raise ValueError("the Claude template does not contain a Claude executable for --allow-read")
    return argv


# Every variable that can point a provider CLI at another account or endpoint.
# A launch into a profile clears all of them, for both providers, so the
# profile's own sign-in is the only identity the agent or its tools can use.
PROVIDER_OVERRIDES = tuple(dict.fromkeys((
    *ai_accounts.AUTH_OVERRIDES["claude"], *ai_accounts.AUTH_OVERRIDES["codex"],
    "ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_VERTEX_PROJECT_ID", "AWS_BEARER_TOKEN_BEDROCK", "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "CLAUDE_CODE_SKIP_VERTEX_AUTH", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID",
    "OPENAI_ORG_ID", "OPENAI_ORGANIZATION", "OPENAI_PROJECT", "OPENAI_PROJECT_ID",
    "CODEX_OSS_BASE_URL", "CODEX_OSS_PORT",
)))
DESK_ACCOUNTS = ("hfs", "lovely")  # the only accounts the tooling desk may ever name


class AccountRefused(ValueError):
    """A desk's account policy forbids this launch."""


def _main_checkout(path: Path):
    """The main checkout of the git repository containing path, read from .git without git."""
    for candidate in (path, *path.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return candidate
        if marker.is_file():
            text = marker.read_text(errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = candidate / text[len("gitdir:"):].strip()
            common = gitdir / (gitdir / "commondir").read_text().strip() if (gitdir / "commondir").is_file() else gitdir
            common = common.resolve()
            return common.parent if common.name == ".git" else None
    return None


def desk_of(directory: Path):
    """The desk a session in directory works for, as desk's find_desk decides it.

    The nearest folder with DESK.md; else a desk under ~/desks (or $DESK_ROOT)
    whose repo link holds the directory, or shares its git repository.
    """
    directory = Path(directory)
    for start in (directory.absolute(), directory.resolve()):
        for candidate in (start, *start.parents):
            if (candidate / "DESK.md").is_file():
                return candidate
    root = Path(os.environ.get("DESK_ROOT") or Path.home() / "desks")
    links, frontier = [], [root]
    for _ in range(4):
        found = []
        for folder in frontier:
            if (folder / "DESK.md").is_file():
                projects = folder / "projects"
                subs = sorted(p for p in projects.iterdir() if (p / "DESK.md").is_file()) if projects.is_dir() else []
                for desk in (folder, *subs):
                    link = desk / "repo"
                    if link.is_symlink() and link.exists():
                        links.append((desk, link.resolve()))
            elif folder.is_dir() and not folder.is_symlink():
                try:
                    found.extend(sorted(p for p in folder.iterdir() if p.is_dir() and not p.is_symlink()
                                        and not p.name.startswith(".")))
                except OSError:
                    pass
        frontier = found
    real = directory.resolve()
    main = _main_checkout(real)

    def best(matches):
        return max(matches, key=lambda m: (len(str(m[1])), -len(str(m[0]))))[0] if matches else None
    return (best([(d, t) for d, t in links if t == real or t in real.parents])
            or (best([(d, t) for d, t in links if _main_checkout(t) == main]) if main else None))


def policy_path():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "desk/accounts.json"


def labelled_desk(environ: Mapping[str, str]):
    """Use Core's desk label when a Herdr process runs outside its desk checkout."""
    terminal = environ.get("HC_TERMINAL_ID")
    if not terminal or not policy_path().is_file():
        return None
    from herdr_history import ADDRESS, HistoryError, result, rpc

    if not ADDRESS.fullmatch(terminal):
        raise AccountRefused("cannot verify the Herdr terminal's desk label")
    try:
        row = result(rpc([("terminal.get", {"terminal": terminal})], timeout=5)[0])
        path = (row.get("labels") or {}).get("desk")
    except (HistoryError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        raise AccountRefused("cannot verify the Herdr terminal's desk label") from exc
    if isinstance(path, str) and Path(path).is_absolute():
        return Path(path)
    return None


def cutover_policy(directory: Path):
    """(desk name, allowed accounts) when the directory's desk is cut over; otherwise None.

    Reads ~/.config/desk/accounts.json, the file `desk` keeps the policy in. A file
    that exists but cannot be read refuses every launch at any desk: it fails closed.
    """
    path = policy_path()
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        config = None
    desks = config.get("desks", {}) if isinstance(config, dict) else None
    if not isinstance(desks, dict):
        if desk_of(directory) is None:
            return None
        raise AccountRefused(f"cannot read the account policy in {path}; launch refused")
    if all(isinstance(p, dict) and p.get("cutover", False) is False for p in desks.values()):
        return None  # nothing is cut over: no need to find the desk
    desk = desk_of(directory)
    if desk is None:
        return None
    name = desk.resolve().name
    policy = desks.get(name)
    if policy is None or (isinstance(policy, dict) and policy.get("cutover", False) is False):
        return None
    accounts = policy.get("accounts") if isinstance(policy, dict) else None
    if (accounts is None or policy.get("cutover") is not True or not isinstance(accounts, list) or not accounts
            or not all(isinstance(a, str) and ai_accounts.LABEL.fullmatch(a) for a in accounts)
            or (name == "tooling" and not set(accounts) <= set(DESK_ACCOUNTS))):
        raise AccountRefused(f"invalid account policy for the {name} desk in {path}; launch refused")
    return name, tuple(accounts)


def check_account(provider: str, directory: Path, profile) -> None:
    """Refuse a launch whose provider home is not a signed-in account the desk allows."""
    policy = cutover_policy(directory)
    if policy is None:
        return
    desk, names = policy
    home = (profile.home(provider) if profile else Path.home() / f".{provider}").resolve()
    for name in names:
        try:
            _, allowed = named_profile(name, provider)
            if Path(allowed) == home and named_status(name, provider)["signed_in"]:
                return
        except (ValueError, OSError, subprocess.SubprocessError):
            continue
    raise AccountRefused(
        f"the {desk} desk runs {provider} only on {' or '.join(names)}: this launch would use another "
        f"account (Personal, unknown or signed out). Start it with desk spawn --account, "
        "and check desk accounts status.")


def launch_profile(provider: str, directory: Path, environ: Mapping[str, str], labelled=None):
    """The profile a launch in directory runs on, after the desk's account policy allows it.

    Every Herdr agent launch passes here: herdr-account and the Codex wrapper at
    exec, and gate launch-spawn and herdr-resume before they start a terminal.
    A pinned home (HERDR_AGENT_HOME) wins over the directory's binding; None
    means the CLI default home.
    """
    pinned = environ.get(PINNED_HOME)
    if pinned is not None:
        home = Path(pinned) if pinned else None
        profile = ai_accounts.Profile("pinned", **{p: home if p == provider else None for p in ai_accounts.PROVIDERS})
    else:
        try:
            profile = ai_accounts.project_profile(directory)
        except ai_accounts.AccountError as exc:
            raise ValueError(f"could not apply this workspace's ai-accounts profile. {exc}") from exc
    check_account(provider, directory, profile)
    if labelled is not None and desk_of(directory) != labelled:
        check_account(provider, labelled, profile)
    return profile


LAUNCH_OPTION_ENV = {"model": "HERDR_AGENT_MODEL", "effort": "HERDR_AGENT_EFFORT"}
LAUNCH_EFFORTS = {
    "claude": "low medium high xhigh max".split(),
    "codex": "minimal low medium high xhigh max ultra".split(),
}


def launch_options(provider, model, effort):
    if model is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", model):
        raise ValueError("--model must be a native model ID or alias (no provider prefix)")
    if effort is not None and effort not in LAUNCH_EFFORTS[provider]:
        raise ValueError(f"--effort for {provider} must be one of: {', '.join(LAUNCH_EFFORTS[provider])}")
    return {key: value for key, value in (("model", model), ("effort", effort)) if value is not None}


def provider_options(provider, options):
    flags = []
    if "model" in options:
        flags.extend(("-m" if provider == "codex" else "--model", options["model"]))
    if "effort" in options:
        effort = options["effort"]
        flags.extend(("-c", f'model_reasoning_effort="{effort}"') if provider == "codex" else ("--effort", effort))
    return flags


def bound_launch(provider: str, argv: list[str], environ: Mapping[str, str], *, carry_pin=False) -> tuple[list[str], dict[str, str]]:
    """Return the command and environment to exec; unbound launches outside a cut-over desk are unchanged."""
    environ = dict(environ)
    directory = ai_accounts._launch_directory(provider, argv[1:])
    profile = launch_profile(provider, directory, environ, labelled=labelled_desk(environ))
    environ.pop(PINNED_HOME, None)
    options = launch_options(provider, **{key: environ.pop(var, None) for key, var in LAUNCH_OPTION_ENV.items()})
    flags = provider_options(provider, options)
    if profile is not None:
        environ = profile.environment(provider, environ)
        for key in PROVIDER_OVERRIDES:
            environ.pop(key, None)
        if carry_pin and (home := getattr(profile, provider)) is not None:
            environ[PINNED_HOME] = str(home)
    if provider == "codex":
        lead = 2 if argv[1:2] and argv[1] in CODEX_ROLE_FLAGS else 1
        argv = [*argv[:lead], *(profile.codex_options() if profile else ()), *flags, *argv[lead:]]
    elif flags:
        for index, word in enumerate(argv):
            if Path(word).name in CLAUDE_EXECUTABLES:
                argv = [*argv[:index + 1], *flags, *argv[index + 1:]]
                break
        else:
            raise ValueError("the Claude template does not contain a Claude executable for --model or --effort")
    return argv, environ


def named_profile(name, provider):
    try:
        profile = ai_accounts.load_profile(name)
    except ai_accounts.AccountError as exc:
        raise ValueError(str(exc)) from exc
    home = getattr(profile, provider)
    if home is None or home == (Path.home() / f".{provider}").resolve():
        raise ValueError(f"{name} has no isolated {provider} home")
    info = home.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError(f"{name}'s {provider} home must be an owner-only directory (0700)")
    return profile, str(home)


def named_status(name, provider):
    profile, home = named_profile(name, provider)
    direct = Path.home() / ".local/share/herdr-tools/bin" / provider
    # Skip the installed Codex shim: it can reapply a workspace binding and
    # its plugin-trust prelude is not part of an authentication probe.
    cli = str(direct) if os.access(direct, os.X_OK) else shutil.which(provider)
    if not cli:
        raise ValueError(f"{provider} CLI not found")
    args = ["auth", "status", "--json"] if provider == "claude" else ["login", "status"]
    env = profile.environment(provider, os.environ)
    for key in ("HC_TERMINAL_ID", PINNED_HOME, "CLAUDE_CODE_ENTRYPOINT", *PROVIDER_OVERRIDES):
        env.pop(key, None)
    result = subprocess.run(profile.command(provider, [cli, *args]), env=env, cwd=Path.home(),
                            capture_output=True, timeout=10)
    output = result.stdout + result.stderr
    signed_in = False
    if result.returncode == 0:
        if provider == "claude":
            try:
                status = json.loads(result.stdout)
                signed_in = status.get("loggedIn") is True and status.get("authMethod") == "claude.ai"
            except (ValueError, AttributeError):
                pass
        else:
            signed_in = b"Logged in using ChatGPT" in output
    return {"home": home, "signed_in": signed_in}


def routed_template(provider):
    """Refuse unless this host's Herdr template for provider starts it through the account launcher.

    Core runs `[provider, task]` with the template of that name; without one it
    would run the bare CLI, which skips launch_profile and keeps the core's
    provider overrides.
    """
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    launcher = Path.home() / ".local/bin" / ("herdr-account" if provider == "claude" else "codex")
    try:
        lines = (config / "herdr-core/templates" / f"{provider}.md").read_text().split("\n")
    except OSError:
        lines = []
    command = next((line[len("command: "):] for line in lines[1:] if line.startswith("command: ")), "")
    if command.split(" ", 1)[0] != str(launcher):
        raise ValueError(f"this host's Herdr {provider} template does not start through {launcher}; "
                         "run deploy/herdr-host.py install")


def check_launch(provider: str, directory: Path, environ: Mapping[str, str]) -> None:
    """Before a template launch starts a terminal: what the launcher would refuse at exec.

    At a cut-over desk the template itself must route through the launcher, or the
    exec-time check would never run.
    """
    launch_profile(provider, directory, environ)
    if cutover_policy(directory) is not None:
        routed_template(provider)


def launch_named(name, provider, task, terminal, cwd, parent, outlive, *, model=None, effort=None, allow_read=None):
    from herdr_history import HistoryError, result, rpc

    options = launch_options(provider, model, effort)
    read_root = scoped_read_root(provider, allow_read)
    if outlive and not parent:
        raise ValueError("an outliving child requires a parent")
    routed_template(provider)
    labels = {"spawned-by": parent or "cli"}
    env = {LAUNCH_OPTION_ENV[key]: value for key, value in options.items()}
    if read_root is not None:
        env[ALLOW_READ_ENV] = read_root
    if name:
        _, home = named_profile(name, provider)
        labels.update({"desk.account": name, "agent.config_dir": home})
        env.update({PINNED_HOME: home, ai_accounts.HOME_VARIABLE[provider]: home})
    launch_profile(provider, Path(cwd), env)
    labels.update({f"agent.{key}": value for key, value in options.items()})
    params = dict(argv=[provider, task], cwd=cwd, name=terminal, caller=parent,
                  parent=parent if outlive else None, no_parent=not outlive,
                  outlive_parent=outlive, wait=False, labels=labels, env=env)
    try:
        return result(rpc([("terminal.run", params)], timeout=145)[0])
    except HistoryError as exc:
        raise ValueError(str(exc)) from exc

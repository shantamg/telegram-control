"""Apply a workspace's ai-accounts binding to a Claude or Codex launch from Herdr."""

from __future__ import annotations

import json
import os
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
CODEX_ROLE_FLAGS = ("--herdr-review", "--herdr-writer")
# Herdr sessions run unattended. Claude Code's "Teach auto mode about your
# environment?" dialog (the bundled auto-mode-setup skill, 2.1.337) waits for a
# person without telling Herdr, so hc send is lost in it, and it offers to scan
# shell history. Its gate reads skillOverrides from the merged settings, which
# --settings joins as one more source.
CLAUDE_SETTINGS = '{"skillOverrides":{"auto-mode-setup":"off"}}'
CLAUDE_EXECUTABLES = ("claude", "claude.exe")


def unattended_claude(argv: list[str]) -> list[str]:
    """argv with CLAUDE_SETTINGS right after the claude executable; unchanged when there is none."""
    if CLAUDE_SETTINGS in argv:
        return argv
    for index, word in enumerate(argv):
        if Path(word).name in CLAUDE_EXECUTABLES:
            return [*argv[:index + 1], "--settings", CLAUDE_SETTINGS, *argv[index + 1:]]
    return argv


def bound_launch(provider: str, argv: list[str], environ: Mapping[str, str]) -> tuple[list[str], dict[str, str]]:
    """Return the command and environment `ai-accounts run` would use; unbound launches are unchanged."""
    environ = dict(environ)
    pinned = environ.pop(PINNED_HOME, None)
    if pinned is not None:
        home = Path(pinned) if pinned else None
        profile = ai_accounts.Profile("pinned", **{p: home if p == provider else None for p in ai_accounts.PROVIDERS})
    else:
        profile = ai_accounts.project_profile(ai_accounts._launch_directory(provider, argv[1:]))
        if profile is None:
            return argv, environ
    environ = profile.environment(provider, environ)
    if provider == "codex":
        for key in ("OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_FEDERATION_RULE_ID"):
            environ.pop(key, None)
    if provider == "codex":
        lead = 2 if argv[1:2] and argv[1] in CODEX_ROLE_FLAGS else 1
        argv = [*argv[:lead], *profile.codex_options(), *argv[lead:]]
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
    for key in ("HC_TERMINAL_ID", PINNED_HOME, "OPENAI_IDENTITY_TOKEN_FILE",
                "OPENAI_FEDERATION_RULE_ID", "CLAUDE_CODE_ENTRYPOINT"):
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


def launch_named(name, provider, task, terminal, cwd, parent, outlive):
    from herdr_history import HistoryError, result, rpc

    _, home = named_profile(name, provider)
    if outlive and not parent:
        raise ValueError("an outliving child requires a parent")
    params = dict(argv=[provider, task], cwd=cwd, name=terminal, caller=parent,
                  parent=parent if outlive else None, no_parent=not outlive,
                  outlive_parent=outlive, wait=False,
                  labels={"spawned-by": parent or "cli", "desk.account": name,
                          "agent.config_dir": home},
                  env={PINNED_HOME: home, ai_accounts.HOME_VARIABLE[provider]: home})
    try:
        return result(rpc([("terminal.run", params)], timeout=145)[0])
    except HistoryError as exc:
        raise ValueError(str(exc)) from exc

"""Apply a workspace's ai-accounts binding to a Claude or Codex launch from Herdr."""

from __future__ import annotations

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
        lead = 2 if argv[1:2] and argv[1] in CODEX_ROLE_FLAGS else 1
        argv = [*argv[:lead], *profile.codex_options(), *argv[lead:]]
    return argv, environ

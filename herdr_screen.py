"""Recognize a Claude Code modal that waits for a person but tells Herdr nothing.

Claude Code reports its own state to Herdr (OSC 7501), and its permission and
folder-trust prompts say `blocked`. Some modals do not: the "Teach auto mode
about your environment?" setup dialog (Claude Code 2.1.337) leaves the status at
`done`, so `hc send` types into the dialog and the message is lost. Those
modals are drawn the same way as a permission prompt, a box whose top border is
a row of `▔` at the bottom of the screen, so the screen shows what the status
does not.
"""

from __future__ import annotations

# Titles of modals that come from Claude Code's onboarding and setup flows.
SETUP_TITLES = (
    "Teach auto mode about your environment?",
    "Try the new fullscreen renderer?",
)
BORDER = "▔"
# The prompt box is ruled with these; a modal replaces it while it is open.
PROMPT_RULE = "─"


def _rule(line: str, char: str) -> bool:
    line = line.strip()
    return len(line) >= 20 and set(line) == {char}


def blocking_dialog(screen: str) -> str | None:
    """What blocks the agent, when the bottom of the screen is a modal box; else None.

    "setup dialog" for Claude Code's setup and onboarding modals, and
    "dialog: <title>" for any other modal shown while the agent is not working.
    """
    lines = screen.rstrip().split("\n")
    border = next(
        (i for i in range(len(lines) - 1, -1, -1)
         if _rule(lines[i], BORDER)),
        None,
    )
    # A modal's border above the prompt box is scrollback (an agent's output), not a modal.
    if border is None or any(_rule(line, PROMPT_RULE) for line in lines[border + 1:]):
        return None
    title = next((line.strip() for line in lines[border + 1:] if line.strip()), "")
    if not title:
        return None
    if title in SETUP_TITLES:
        return "setup dialog"
    return f"dialog: {title[:80]}"

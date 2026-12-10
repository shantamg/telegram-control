"""A modal Claude Code does not report to Herdr is read from the screen."""

from tests import live_manager_guard  # noqa: F401
from pathlib import Path
import unittest
from unittest.mock import patch

import herdr_screen
import herdr_telegram
from durable_store import StoreError

# Captured with `hc read` from a renewed lead on 2026-12-05 (Claude Code 2.1.337,
# --permission-mode auto) while hc reported it `done`; the transcript above the
# dialog is replaced with one line.
SETUP_DIALOG = (Path(__file__).parent / "fixtures/claude-auto-mode-setup-dialog.txt").read_text()
RULE = "─" * 60
# An idle Codex terminal (mmc-bot t5f, 2026-12-05) with a row of `▔` above its
# composer, which Codex draws and Claude Code's prompt rule does not follow.
# Captured with `hc read`; the transcript is cut to two lines, the cwd and
# title made generic, and the `▔` row restored where the verifier saw it.
CODEX_IDLE = (Path(__file__).parent / "fixtures/codex-idle-composer.txt").read_text()
IDLE = f"● Done.\n\n✻ Baked for 9s · done 5:18 PM\n\n{RULE}\n❯\xa0\n{RULE}\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"


class BlockingDialogTest(unittest.TestCase):
    def test_auto_mode_setup_dialog_is_a_setup_dialog(self):
        self.assertEqual(herdr_screen.blocking_dialog(SETUP_DIALOG), "setup dialog")

    def test_idle_prompt_is_not_blocked(self):
        self.assertIsNone(herdr_screen.blocking_dialog(IDLE))
        self.assertIsNone(herdr_screen.blocking_dialog(""))

    def test_dialog_quoted_in_scrollback_above_the_prompt_is_not_blocked(self):
        # An agent that printed a captured dialog (as this change's own worker did) is idle.
        self.assertIsNone(herdr_screen.blocking_dialog(SETUP_DIALOG + IDLE))

    def test_other_modal_names_its_title(self):
        screen = "● Done.\n\n" + "▔" * 60 + "\n  Pick a theme\n\n  ❯ Dark\n    Light\n"
        self.assertEqual(herdr_screen.blocking_dialog(screen), "dialog: Pick a theme")


class ScreenStatusTest(unittest.TestCase):
    def status(self, app, state, read):
        with patch.object(herdr_telegram, "hc", side_effect=read) as hc:
            return herdr_telegram.screen_status("t1", app, state), hc

    def test_claude_setup_dialog_is_blocked(self):
        status, hc = self.status("claude-code", "done", [{"text": SETUP_DIALOG}])
        self.assertEqual(status, "blocked: setup dialog")
        hc.assert_called_once_with("read", "t1")

    def test_codex_screen_is_not_read(self):
        # Read as Claude's, this screen would be a modal titled "› Ask Codex to do anything".
        self.assertIsNotNone(herdr_screen.blocking_dialog(CODEX_IDLE))
        status, hc = self.status("codex", "idle", [{"text": CODEX_IDLE}])
        self.assertEqual(status, "idle")
        hc.assert_not_called()

    def test_failed_read_keeps_the_reported_state(self):
        for failure in (StoreError("Could not confirm the result from Herdr Core."),
                        herdr_telegram.HerdrBusy("busy")):
            status, _ = self.status("claude-code", "done", failure)
            self.assertEqual(status, "done")

    def test_working_agent_is_not_read(self):
        status, hc = self.status("claude-code", "working", [{"text": SETUP_DIALOG}])
        self.assertEqual(status, "working")
        hc.assert_not_called()


if __name__ == "__main__":
    unittest.main()

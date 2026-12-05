"""A modal Claude Code does not report to Herdr is read from the screen."""

from pathlib import Path
import unittest

import herdr_screen

# Captured with `hc read` from a renewed lead on 2026-12-05 (Claude Code 2.1.337,
# --permission-mode auto) while hc reported it `done`; the transcript above the
# dialog is replaced with one line.
SETUP_DIALOG = (Path(__file__).parent / "fixtures/claude-auto-mode-setup-dialog.txt").read_text()
RULE = "─" * 60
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


if __name__ == "__main__":
    unittest.main()

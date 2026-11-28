import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/herdr-session/scripts/herdr-spawn"


class HerdrSpawnTest(unittest.TestCase):
    def spawn(self, parent, *options):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            shutil.copy2(SCRIPT, folder / SCRIPT.name)
            for tool in ("hc", "herdr-show"):
                stub = folder / tool
                stub.write_text(
                    "#!/usr/bin/env python3\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    "Path(os.environ['HERDR_TEST_LOG'], Path(sys.argv[0]).name + '.json')"
                    ".write_text(json.dumps(sys.argv[1:]))\n"
                    "print(json.dumps({'address': 't1p', 'first_message': {'sent': True}}))\n"
                )
                stub.chmod(0o755)
            env = dict(os.environ, HC_TERMINAL_ID=parent, HERDR_TEST_LOG=directory)
            env["PATH"] = directory + os.pathsep + env["PATH"]
            output = subprocess.check_output(
                [str(folder / SCRIPT.name), "--name", "child", *options, "--", "Do work"],
                text=True, env=env,
            )
            self.assertEqual(json.loads(output), {
                "terminal": "t1p", "task_sent": True, "shown_in_app": True,
            })
            return tuple(json.loads((folder / f"{tool}.json").read_text())
                         for tool in ("hc", "herdr-show"))

    def test_child_and_grandchild_report_to_immediate_parent(self):
        for parent in ("t1n", "t1p"):
            with self.subTest(parent=parent):
                launch, show = self.spawn(parent, "--tab", "Fix booking")
                self.assertIn("--outlive-parent", launch)
                self.assertNotIn("--no-parent", launch)
                self.assertIn(f"spawned-by={parent}", launch)
                self.assertIn(f'hc send {parent} "<result>"', launch[-1])
                self.assertEqual(show, ["t1p", "--tab", "Fix booking", "--inherit-from", parent])

    def test_explicit_space_and_tab_reach_show_with_no_report(self):
        launch, show = self.spawn("t1n", "--space", "Lovely Mobile", "--tab", "Fix booking", "--no-report")
        self.assertIn("--no-parent", launch)
        self.assertEqual(launch[-1], "Do work")
        self.assertEqual(show, ["t1p", "--tab", "Fix booking", "--space", "Lovely Mobile"])

    def test_no_report_still_inherits_visible_space(self):
        launch, show = self.spawn("t1n", "--no-report")
        self.assertIn("--no-parent", launch)
        self.assertEqual(show, ["t1p", "--inherit-from", "t1n"])

    def test_spawn_outside_herdr_has_no_parent_or_space(self):
        launch, show = self.spawn("")
        self.assertIn("--no-parent", launch)
        self.assertEqual(show, ["t1p"])

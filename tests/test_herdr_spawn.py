from tests import live_manager_guard  # noqa: F401
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "skills/herdr-session/scripts/herdr-spawn"


class HerdrSpawnTest(unittest.TestCase):
    STUB = (
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['HERDR_TEST_LOG'], Path(sys.argv[0]).name + '.json')"
        ".write_text(json.dumps(sys.argv[1:]))\n"
        "print(json.dumps({'address': 't1p', 'first_message': {'sent': True}}))\n"
    )

    def run_spawn(self, folder, parent, *options):
        """Run herdr-spawn from `folder`, with hc only where a host installs it."""
        shutil.copy2(SCRIPT, folder / SCRIPT.name)
        show = folder / "herdr-show"
        show.write_text(self.STUB)
        show.chmod(0o755)
        # The PATH a terminal gets from an hc server started over non-login ssh.
        env = dict(os.environ, HC_TERMINAL_ID=parent, HERDR_TEST_LOG=str(folder),
                   HOME=str(folder / "home"), PATH="/usr/bin:/bin")
        return subprocess.run(
            [str(folder / SCRIPT.name), "--name", "child", *options, "--", "Do work"],
            text=True, env=env, capture_output=True,
        )

    def spawn(self, parent, *options):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            hc = folder / "home/.local/bin/hc"
            hc.parent.mkdir(parents=True)
            hc.write_text(self.STUB)
            hc.chmod(0o755)
            result = self.run_spawn(folder, parent, *options)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {
                "terminal": "t1p", "task_sent": True, "shown_in_app": True,
            })
            return tuple(json.loads((folder / f"{tool}.json").read_text())
                         for tool in ("hc", "herdr-show"))

    def test_help_advertises_read_scope_without_starting_a_terminal(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            result = self.run_spawn(folder, "", "--help")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--allow-read DESK", result.stdout)
            self.assertEqual(list(folder.glob("*.json")), [])

    def test_missing_hc_fails_before_starting_anything(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            result = self.run_spawn(folder, "t1n")
            self.assertEqual(result.returncode, 127)
            self.assertIn("hc not found in", result.stderr)
            self.assertFalse((folder / "herdr-show.json").exists())

    def test_strict_launch_fails_closed_and_uses_gate_to_launch(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            hc = folder / "home/.local/bin/hc"
            hc.parent.mkdir(parents=True)
            hc.write_text(self.STUB)
            hc.chmod(0o755)
            result = self.run_spawn(folder, "", "--require-capacity")
            self.assertEqual(result.returncode, 127)
            self.assertIn("capacity check unavailable", result.stderr)
            self.assertFalse((folder / "hc.json").exists())

            gate = hc.with_name("gate")
            gate.write_text("#!/bin/sh\n[ \"$1\" = launch-spawn ] || exit 2\nexit 75\n")
            gate.chmod(0o755)
            result = self.run_spawn(folder, "", "--require-capacity")
            self.assertEqual(result.returncode, 75)
            self.assertFalse((folder / "hc.json").exists())

            gate.write_text("#!/bin/sh\n[ \"$1\" = launch-spawn ] && [ \"$2\" = --name ] && "
                            "[ \"$6\" = -- ] && [ \"$7\" = codex ] && [ \"$8\" = 'Do work' ] || exit 2\n"
                            'exec "$HOME/.local/bin/hc" run\n')
            result = self.run_spawn(folder, "", "--require-capacity")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["terminal"], "t1p")

    def test_legacy_spawn_stops_when_the_gate_refuses_or_cannot_use_its_config(self):
        for code, started in ((75, False), (78, False), (1, True), (0, True)):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                hc = folder / "home/.local/bin/hc"
                hc.parent.mkdir(parents=True)
                hc.write_text(self.STUB)
                hc.chmod(0o755)
                gate = hc.with_name("gate")
                gate.write_text(f"#!/bin/sh\n[ \"$1 $2\" = \"check spawn\" ] || exit 2\nexit {code}\n")
                gate.chmod(0o755)
                result = self.run_spawn(folder, "t1")
                self.assertEqual(result.returncode, 0 if started else code, result.stderr)
                self.assertEqual((folder / "hc.json").exists(), started)

    def test_named_account_goes_through_capacity_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            hc = folder / "home/.local/bin/hc"
            hc.parent.mkdir(parents=True)
            for binary in (hc, hc.with_name("gate")):
                binary.write_text(self.STUB)
                binary.chmod(0o755)
            result = self.run_spawn(folder, "", "--account", "hfs")
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = json.loads((folder / "gate.json").read_text())
            self.assertEqual(argv[-5:], ["--account", "hfs", "--", "codex", "Do work"])
            self.assertFalse((folder / "hc.json").exists())

    def test_model_and_effort_trigger_capacity_gate_even_without_account(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "home/.local/bin"
            binary.mkdir(parents=True)
            for tool in ("hc", "gate"):
                (binary / tool).write_text(self.STUB)
                (binary / tool).chmod(0o755)
            result = self.run_spawn(folder, "", "--agent", "claude", "--model", "fable", "--effort", "high")
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = json.loads((folder / "gate.json").read_text())
            self.assertEqual(argv[-7:], ["--model", "fable", "--effort", "high", "--", "claude", "Do work"])
            self.assertFalse((folder / "hc.json").exists())

    def test_read_scope_uses_gate_even_without_an_account_or_model(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            binary = folder / "home/.local/bin"
            binary.mkdir(parents=True)
            for tool in ("hc", "gate"):
                (binary / tool).write_text(self.STUB)
                (binary / tool).chmod(0o755)
            root = str(folder / "new desk")
            result = self.run_spawn(folder, "", "--agent", "claude", "--allow-read", root)
            self.assertEqual(result.returncode, 0, result.stderr)
            argv = json.loads((folder / "gate.json").read_text())
            self.assertEqual(argv[-5:], ["--allow-read", root, "--", "claude", "Do work"])
            self.assertFalse((folder / "hc.json").exists())

    def test_plain_launch_asks_the_account_launcher_first(self):
        for verdict in (0, 2):
            with self.subTest(verdict=verdict), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory)
                hc = folder / "home/.local/bin/hc"
                hc.parent.mkdir(parents=True)
                hc.write_text(self.STUB)
                hc.chmod(0o755)
                check = hc.with_name("herdr-account")
                check.write_text(self.STUB + f"sys.exit({verdict})\n")
                check.chmod(0o755)
                result = self.run_spawn(folder, "", "--cwd", "/srv/desk")
                self.assertEqual(json.loads((folder / "herdr-account.json").read_text()),
                                 ["--check", "codex", "/srv/desk"])
                self.assertEqual(result.returncode, verdict, result.stderr)
                self.assertEqual((folder / "hc.json").exists(), verdict == 0)

    def test_remote_spawn_uses_destination_policy_before_starting(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                folder = Path(directory).resolve()
                hc = folder / "home/.local/bin/hc"
                hc.parent.mkdir(parents=True)
                destination = folder / "remote"
                dest_bin = destination / ".local/bin"
                dest_bin.mkdir(parents=True)
                work = destination / "desks/tooling"
                work.mkdir(parents=True)
                (work / "DESK.md").touch()
                config = destination / ".config"
                policy = config / "desk/accounts.json"
                policy.parent.mkdir(parents=True)
                templates = config / "herdr-core/templates"
                templates.mkdir(parents=True)
                (templates / f"{provider}.md").write_text(f"---\ncommand: {provider}\n---\n")
                hc.write_text(
                    f"#!{sys.executable}\n"
                    "import os, sys\n"
                    "if sys.argv[1] == 'exec':\n"
                    "    assert sys.argv[2:6:2] == ['--on', '--cwd']\n"
                    "    assert sys.argv[3] == 'other-host'\n"
                    f"    home = {str(destination)!r}\n"
                    "    env = {'HOME': home, 'PATH': '/usr/bin:/bin'}\n"
                    "    os.chdir(sys.argv[5])\n"
                    "    os.execvpe('sh', sys.argv[sys.argv.index('--') + 1:], env)\n"
                    + self.STUB.partition("\n")[2]
                )
                hc.chmod(0o755)
                options = ("--on", "other-host", "--agent", provider, "--cwd", str(work))
                result = self.run_spawn(folder, "", *options)
                self.assertEqual(result.returncode, 2)
                self.assertIn("herdr-account is unavailable on the destination", result.stderr)
                self.assertFalse((folder / "hc.json").exists())

                # Run the real account policy check with the destination's home and cwd.
                check = dest_bin / "herdr-account"
                check.write_text(
                    f"#!{sys.executable}\n"
                    "import sys\n"
                    "from pathlib import Path\n"
                    f"sys.path.insert(0, {str(SCRIPT.parents[3])!r})\n"
                    "import herdr_accounts\n"
                    "flag, provider, cwd = sys.argv[1:]\n"
                    "assert flag == '--check'\n"
                    "try:\n"
                    "    herdr_accounts.check_launch(provider, Path(cwd), {})\n"
                    "except ValueError as exc:\n"
                    "    sys.exit(str(exc))\n"
                )
                check.chmod(0o755)
                for cutover in (True, False):
                    with self.subTest(cutover=cutover):
                        policy.write_text(json.dumps({"desks": {"tooling": {
                            "accounts": ["hfs", "lovely"], "cutover": cutover,
                        }}}))
                        result = self.run_spawn(folder, "", *options)
                        self.assertEqual(result.returncode, 2 if cutover else 0, result.stderr)
                        if cutover:
                            self.assertIn("only on hfs or lovely", result.stderr)
                            self.assertFalse((folder / "hc.json").exists())
                        else:
                            argv = json.loads((folder / "hc.json").read_text())
                            self.assertEqual(argv[-4:], ["--on", "other-host", provider, "Do work"])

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

from tests import live_manager_guard as guard
import os
from pathlib import Path
import shutil
import subprocess
import unittest

GUARD_IMPORT = "from tests import live_manager_guard"


class LiveManagerGuardTest(unittest.TestCase):
    def test_every_test_module_imports_the_guard_before_anything_else(self):
        for path in sorted(Path(__file__).parent.glob("test_*.py")):
            imports = [line for line in path.read_text().splitlines()
                       if line.startswith(("import ", "from ")) and not line.startswith("from __future__")]
            with self.subTest(module=path.name):
                self.assertTrue(imports and imports[0].startswith(GUARD_IMPORT),
                                f"{path.name} must start with `{GUARD_IMPORT}`")

    def test_a_test_that_runs_a_manager_cli_fails_and_names_the_call(self):
        class Reaches(unittest.TestCase):
            def test_reload(self):
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)

            def test_nothing(self):
                pass

        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(Reaches).run(result)

        self.assertEqual([test.id().rsplit(".", 1)[1] for test, _ in result.failures], ["test_reload"])
        self.assertIn("reached the live service manager: systemctl --user daemon-reload", result.failures[0][1])

    def test_a_real_systemctl_outside_the_stand_ins_finds_no_manager(self):
        self.assertEqual(os.environ["XDG_RUNTIME_DIR"], str(guard.RUNTIME))
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", os.environ)
        self.assertEqual(list(guard.RUNTIME.iterdir()), [])
        path = os.pathsep.join(part for part in os.environ["PATH"].split(os.pathsep) if part != str(guard.BIN))
        real = shutil.which("systemctl", path=path)
        if real is None:
            self.skipTest("no systemctl on this host")
        done = subprocess.run([real, "--user", "is-system-running"], capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Failed to connect to bus", done.stderr)


if __name__ == "__main__":
    unittest.main()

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

    def failures(self, case: type) -> list[tuple[str, str]]:
        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
        self.assertEqual(result.errors, [])
        return [(test.id().rsplit(".", 1)[1], trace) for test, trace in result.failures]

    def real_systemctl(self) -> str:
        path = os.pathsep.join(part for part in os.environ["PATH"].split(os.pathsep) if part != str(guard.BIN))
        real = shutil.which("systemctl", path=path)
        if real is None:
            self.skipTest("no systemctl on this host")
        return real

    def test_a_test_that_runs_a_manager_cli_fails_and_names_the_call(self):
        class Reaches(unittest.TestCase):
            def test_reload(self):
                subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)

            def test_nothing(self):
                pass

        [(name, trace)] = self.failures(Reaches)
        self.assertEqual(name, "test_reload")
        self.assertIn("reached the live service manager: systemctl --user daemon-reload", trace)

    def test_the_real_binary_is_refused_by_absolute_path_and_on_a_path_without_the_stand_ins(self):
        real = self.real_systemctl()

        class Reaches(unittest.TestCase):
            def test_absolute(self):
                with self.assertRaises(PermissionError):
                    subprocess.run([real, "--user", "daemon-reload"])

            def test_bare_path(self):
                with self.assertRaises(PermissionError):
                    subprocess.run(["systemctl", "--user", "daemon-reload"],
                                   env={**os.environ, "PATH": "/usr/bin:/bin"})

        failures = self.failures(Reaches)
        self.assertEqual(sorted(name for name, _ in failures), ["test_absolute", "test_bare_path"])
        for _, trace in failures:
            self.assertIn("systemctl --user daemon-reload", trace)

    def test_a_real_manager_cli_in_a_child_finds_no_manager(self):
        self.assertEqual(os.environ["XDG_RUNTIME_DIR"], str(guard.RUNTIME))
        self.assertEqual(list(guard.RUNTIME.iterdir()), [])
        self.assertEqual(os.environ["DBUS_SYSTEM_BUS_ADDRESS"], f"unix:path={guard.ROOT / 'system_bus_socket'}")
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", os.environ)
        real = self.real_systemctl()
        for scope in ("--user ", ""):
            with self.subTest(scope=scope or "system"):
                # A shell runs it, so the in-process refusal does not apply: what a child would do on its own.
                done = subprocess.run(f"{real} {scope}is-system-running", shell=True, capture_output=True, text=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("Failed to connect to bus", done.stderr)


if __name__ == "__main__":
    unittest.main()

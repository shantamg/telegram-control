import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch


DEPLOY_SCRIPTS = Path(__file__).resolve().parents[1] / "deploy"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, DEPLOY_SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


herdr_run = load("herdr_run", "herdr-run.py")
OLD, NEW = "a" * 40, "b" * 40


class UpdateHoldTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.deploy = Path(directory.name).resolve() / "telegram-control"
        self.app_target = self.deploy / ("app-" + OLD)
        self.app_target.mkdir(parents=True)
        (self.deploy / "app").symlink_to(self.app_target.name)
        self.release = self.deploy / ("app-" + NEW)
        self.release.mkdir()
        self.restart = self.deploy / ".receiver-reload-pending"

    def fake_git(self, checkout, *args, timeout=30):
        if args[0] == "ls-remote":
            return NEW + "\trefs/heads/main"
        if args[0] == "remote":
            return "https://example.test/telegram-control.git"
        if args[0] == "rev-parse":
            return NEW if Path(checkout) == self.release else OLD
        raise AssertionError(f"unexpected git call {args}")

    def refresh(self):
        git = Mock(side_effect=self.fake_git)
        run = Mock(return_value=subprocess.CompletedProcess([], 0))
        stderr = io.StringIO()
        with patch.object(herdr_run, "git", git), patch.object(herdr_run.subprocess, "run", run), \
                patch.object(herdr_run.sys, "platform", "linux"), contextlib.redirect_stderr(stderr):
            herdr_run.refresh(self.deploy)
        return git, run, stderr.getvalue()

    def hold(self, text):
        (self.deploy / ".hold-updates").write_text(text)

    def test_hold_skips_check_install_and_restart(self):
        self.hold("canary is slam-bot\nsecond line\n")
        self.restart.touch()
        git, run, stderr = self.refresh()
        git.assert_not_called()
        run.assert_not_called()
        self.assertTrue(self.restart.exists())
        self.assertFalse((self.deploy / ".last-update-check").exists())
        self.assertEqual((self.deploy / "app").resolve(), self.app_target)
        self.assertEqual(stderr, (
            f"Herdr updates are on hold on this host ({self.deploy}/.hold-updates): "
            "canary is slam-bot. Remove the file to resume.\n"
        ))

    def test_hold_notice_is_rate_limited(self):
        self.hold("")
        self.assertIn(": no reason given. Remove", self.refresh()[2])
        self.assertEqual(self.refresh()[2], "")
        os.utime(self.deploy / ".hold-notice", (0, 0))
        self.assertIn("on hold", self.refresh()[2])

    def test_unreadable_hold_still_holds(self):
        (self.deploy / ".hold-updates").mkdir()
        git, run, stderr = self.refresh()
        git.assert_not_called()
        run.assert_not_called()
        self.assertIn("could not read it", stderr)
        (self.deploy / ".hold-updates").rmdir()
        self.hold("reason")
        os.utime(self.deploy / ".hold-notice", (0, 0))
        with patch.object(Path, "open", side_effect=PermissionError("denied")):
            git, run, stderr = self.refresh()
        git.assert_not_called()
        self.assertIn("could not read it (denied)", stderr)

    def test_without_hold_updates_install_and_restart(self):
        self.restart.touch()
        git, run, stderr = self.refresh()
        self.assertEqual(stderr, "")
        git.assert_any_call(self.deploy / "app", "ls-remote", "--exit-code", "origin",
                            "refs/heads/main", timeout=8)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[1], [sys.executable, str(self.release / "deploy/herdr-host.py"),
                                       "install"])
        self.assertEqual(commands[2][2], "request-restart")
        self.assertFalse(self.restart.exists())
        self.assertTrue((self.deploy / ".last-update-check").exists())

    def test_held_launcher_still_dispatches_the_installed_release(self):
        self.hold("staged rollout")
        script = self.deploy / "app/deploy/herdr-run.py"
        git, run, execv = Mock(), Mock(), Mock()
        with patch.object(herdr_run, "__file__", str(script)), \
                patch.object(herdr_run, "git", git), patch.object(herdr_run.subprocess, "run", run), \
                patch.object(herdr_run.sys, "argv", ["herdr-run.py", "herdr-telegram", "new"]), \
                patch.object(herdr_run.os, "execv", execv), patch.dict(os.environ), \
                contextlib.redirect_stderr(io.StringIO()):
            herdr_run.main()
        git.assert_not_called()
        run.assert_not_called()
        execv.assert_called_once_with(
            sys.executable, [sys.executable, str(self.deploy / "app/herdr_telegram.py"), "new"])


class HoldCommandTest(unittest.TestCase):
    def test_hold_release_and_status(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            deploy = home / ".local/share/telegram-control"
            checkout = deploy / "app-first"
            checkout.mkdir(parents=True)
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="",
                       GIT_CONFIG_GLOBAL=os.devnull)
            for args in (("init", "-q"), ("-c", "user.name=t", "-c", "user.email=t@example.test",
                                          "commit", "-q", "--allow-empty", "-m", "first")):
                subprocess.run(["git", "-C", str(checkout), *args], check=True, env=env)
            revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                               text=True).strip()
            (deploy / "app").symlink_to(checkout.name)

            def host(*args, check=True):
                return subprocess.run([sys.executable, str(DEPLOY_SCRIPTS / "herdr-host.py"),
                                       *args, "--home", str(home)],
                                      env=env, capture_output=True, text=True, check=check)

            status = json.loads(host("hold-status").stdout)
            self.assertEqual((status["release"], status["revision"], status["held"]),
                             (str(checkout), revision, False))
            self.assertNotIn("reason", status)

            held = json.loads(host("hold", "canary is slam-bot").stdout)
            self.assertEqual((held["held"], held["reason"]), (True, "canary is slam-bot"))
            self.assertEqual((deploy / ".hold-updates").read_text(), "canary is slam-bot\n")
            self.assertEqual(herdr_run.hold_reason(deploy), "canary is slam-bot")
            self.assertEqual(json.loads(host("hold-status").stdout)["reason"], "canary is slam-bot")

            (deploy / ".last-update-check").touch()
            self.assertFalse(json.loads(host("release").stdout)["held"])
            self.assertFalse((deploy / ".hold-updates").exists())
            self.assertFalse((deploy / ".last-update-check").exists())
            self.assertEqual(host("release").returncode, 0)

            self.assertEqual(host("hold", check=False).returncode, 2)
            self.assertEqual(host("release", "why", check=False).returncode, 2)


if __name__ == "__main__":
    unittest.main()

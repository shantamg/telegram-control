import contextlib
import fcntl
import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch


DEPLOY_SCRIPTS = Path(__file__).resolve().parents[1] / "deploy"


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, DEPLOY_SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


herdr_run = load("herdr_run", "herdr-run.py")
herdr_host = load("herdr_host_hold", "herdr-host.py")
GENERIC = "the hold file is not a readable regular file"
NOTICE = "Herdr updates are on hold on this host. See: herdr-host.py hold-status\n"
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
        self.assertEqual(stderr, NOTICE)

    def test_hold_notice_prints_on_every_use(self):
        self.hold("")
        self.assertEqual(herdr_run.hold_reason(self.deploy), "no reason given")
        for _ in range(2):
            self.assertEqual(self.refresh()[2], NOTICE)
        self.assertEqual(sorted(p.name for p in self.deploy.iterdir() if p.name.startswith(".")),
                         [".hold-updates"])

    def assert_held_generically(self):
        git, run, stderr = self.refresh()
        git.assert_not_called()
        run.assert_not_called()
        self.assertEqual(stderr, NOTICE)
        self.assertEqual(herdr_run.hold_reason(self.deploy), GENERIC)

    def test_directory_holds(self):
        (self.deploy / ".hold-updates").mkdir()
        self.assert_held_generically()

    def test_fifo_holds_without_blocking(self):
        os.mkfifo(self.deploy / ".hold-updates")
        outcome = []
        worker = threading.Thread(target=lambda: outcome.append(self.assert_held_generically() or 1),
                                  daemon=True)
        worker.start()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "reading a FIFO hold file blocked")
        self.assertEqual(len(outcome), 1)

    def test_symlink_holds_without_echoing_its_target(self):
        secret = self.deploy / "secret.txt"
        secret.write_text("private token\n")
        (self.deploy / ".hold-updates").symlink_to(secret)
        self.assert_held_generically()
        (self.deploy / ".hold-updates").unlink()
        (self.deploy / ".hold-updates").symlink_to(self.deploy / "missing")
        self.assert_held_generically()

    def test_hold_set_while_launcher_waits_on_the_lock(self):
        lock = (self.deploy / ".update.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        waiting = threading.Event()
        real_flock = fcntl.flock

        def flock(*args):
            waiting.set()
            return real_flock(*args)

        lock_free_when_printing = []

        class Stderr(io.StringIO):
            def write(inner, text):
                with (self.deploy / ".update.lock").open("a") as probe:
                    try:
                        real_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        lock_free_when_printing.append(True)
                    except BlockingIOError:
                        lock_free_when_printing.append(False)
                return super().write(text)

        result = []

        def launch():
            git, run = Mock(), Mock()
            with patch.object(herdr_run, "git", git), \
                    patch.object(herdr_run.subprocess, "run", run), \
                    contextlib.redirect_stderr(Stderr()) as stderr:
                herdr_run.refresh(self.deploy)
            result.append((git, run, stderr.getvalue()))

        with patch.object(herdr_run.fcntl, "flock", side_effect=flock):
            worker = threading.Thread(target=launch, daemon=True)
            worker.start()
            self.assertTrue(waiting.wait(5))
            self.assertTrue(worker.is_alive())
            self.hold("set while a launcher waited")
            fcntl.flock(lock, fcntl.LOCK_UN)
            worker.join(5)
        git, run, stderr = result[0]
        git.assert_not_called()
        run.assert_not_called()
        self.assertEqual(stderr, NOTICE)
        self.assertEqual(set(lock_free_when_printing), {True})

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

    def test_held_launcher_dispatches_while_an_update_holds_the_lock(self):
        self.hold("staged rollout")
        lock = (self.deploy / ".update.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        script = self.deploy / "app/deploy/herdr-run.py"
        git, run, execv = Mock(), Mock(), Mock()
        with patch.object(herdr_run, "__file__", str(script)), \
                patch.object(herdr_run, "git", git), patch.object(herdr_run.subprocess, "run", run), \
                patch.object(herdr_run.sys, "argv", ["herdr-run.py", "herdr-telegram", "new"]), \
                patch.object(herdr_run.os, "execv", execv), patch.dict(os.environ), \
                contextlib.redirect_stderr(io.StringIO()):
            worker = threading.Thread(target=herdr_run.main, daemon=True)
            worker.start()
            worker.join(5)
        self.assertFalse(worker.is_alive(), "a held launcher waited on the update lock")
        git.assert_not_called()
        run.assert_not_called()
        execv.assert_called_once_with(
            sys.executable, [sys.executable, str(self.deploy / "app/herdr_telegram.py"), "new"])


def install_launcher(home, deploy, release="app-first"):
    """Lay out an installed release and the herdr-telegram launcher that runs it."""
    (deploy / release / "deploy").mkdir(parents=True, exist_ok=True)
    (deploy / release / "deploy/herdr-run.py").touch()
    (deploy / "app").symlink_to(release)
    launcher = home / ".local/bin/herdr-telegram"
    launcher.parent.mkdir(parents=True, exist_ok=True)
    launcher.write_text(f"#!/bin/sh\nexec /usr/bin/python3 {deploy}/app/deploy/herdr-run.py "
                        'herdr-telegram "$@"\n')


def ls_remote(revision):
    """Fake subprocess.run answering git ls-remote for main with this revision."""
    return Mock(return_value=subprocess.CompletedProcess(
        [], 0, f"{revision}\trefs/heads/main\n", ""))


class HoldCommandTest(unittest.TestCase):
    def home(self, install=True):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        home = Path(directory.name).resolve()
        environment = patch.dict(os.environ, {"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": ""})
        environment.start()
        self.addCleanup(environment.stop)
        deploy = home / ".local/share/telegram-control"
        if install:
            install_launcher(home, deploy)
        return home, deploy

    def test_hold_commands_use_the_launchers_directory_when_xdg_data_home_differs(self):
        home, deploy = self.home()
        other = home / "other-data"
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(other)}):
            self.assertEqual(herdr_host.hold(home, "canary")["hold_file"],
                             str(deploy / ".hold-updates"))
            self.assertEqual(herdr_run.hold_reason(deploy), "canary")
            self.assertEqual(herdr_host.hold_status(home)["reason"], "canary")
            with patch.object(herdr_host.subprocess, "run", ls_remote(NEW)):
                herdr_host.release(home, NEW)
            self.assertIsNone(herdr_run.hold_reason(deploy))
        self.assertFalse(other.exists())

    def test_hold_commands_refuse_without_an_installed_launcher(self):
        home, deploy = self.home(install=False)
        for command in (lambda: herdr_host.hold(home, "canary"),
                        lambda: herdr_host.release(home), lambda: herdr_host.hold_status(home)):
            with self.assertRaisesRegex(ValueError, "No installed Herdr launcher"):
                command()
        self.assertFalse(deploy.exists())
        # A launcher whose release is gone points at nothing to hold either.
        elsewhere = home / "elsewhere/telegram-control"
        install_launcher(home, elsewhere)
        for path in (elsewhere / "app", elsewhere / "app-first/deploy/herdr-run.py"):
            path.unlink()
        script = elsewhere / "app/deploy/herdr-run.py"
        with self.assertRaises(ValueError) as refused:
            herdr_host.hold(home, "canary")
        self.assertEqual(str(refused.exception), (
            f"The Herdr launcher at {home / '.local/bin/herdr-telegram'} points to {script}, "
            "which is missing. Nothing was changed."))
        self.assertFalse((elsewhere / ".hold-updates").exists())
        self.assertFalse(deploy.exists())

    def test_hold_waits_for_an_update_in_progress(self):
        home, deploy = self.home()
        lock = (deploy / ".update.lock").open("a")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with patch.object(herdr_host, "LOCK_TIMEOUT", 0.3):
            with self.assertRaisesRegex(ValueError, "update is still running"):
                herdr_host.hold(home, "too soon")
            self.assertFalse((deploy / ".hold-updates").exists())
            timer = threading.Timer(0.1, fcntl.flock, (lock, fcntl.LOCK_UN))
            timer.start()
            self.assertTrue(herdr_host.hold(home, "after the update")["held"])
            timer.join()
        with patch.object(herdr_host, "LOCK_TIMEOUT", 0.3):
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError, "update is still running"):
                herdr_host.release(home)
            self.assertTrue((deploy / ".hold-updates").exists())

    def test_hold_replaces_the_marker_without_reading_it(self):
        home, deploy = self.home()
        secret = deploy / "secret.txt"
        secret.write_text("keep me\n")
        (deploy / ".hold-updates").symlink_to(secret)
        with patch.object(Path, "read_bytes", side_effect=AssertionError("read the marker")):
            herdr_host.hold(home, "first")
            herdr_host.hold(home, "second")
        marker = deploy / ".hold-updates"
        self.assertFalse(marker.is_symlink())
        self.assertEqual(marker.read_text(), "second\n")
        self.assertEqual(secret.read_text(), "keep me\n")

    def test_failed_hold_write_keeps_the_marker_and_leaves_no_staging_file(self):
        home, deploy = self.home()
        herdr_host.hold(home, "original")
        before = sorted(p.name for p in deploy.iterdir())
        with patch.object(herdr_host.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                herdr_host.hold(home, "replacement")
        self.assertEqual(sorted(p.name for p in deploy.iterdir()), before)
        self.assertEqual((deploy / ".hold-updates").read_text(), "original\n")

    def test_hold_and_release_report_without_git(self):
        home, deploy = self.home()
        run = Mock(side_effect=FileNotFoundError("git"))
        with patch.object(herdr_host.subprocess, "run", run):
            self.assertEqual(herdr_host.hold(home, "\n canary\nmore"), {
                "held": True, "reason": "canary", "hold_file": str(deploy / ".hold-updates")})
            run.assert_not_called()
            status = herdr_host.hold_status(home)
            self.assertEqual((status["release"], status["revision"], status["held"]),
                             (str(deploy / "app-first"), None, True))
            self.assertEqual(run.call_count, 1)
            with self.assertRaisesRegex(ValueError,
                                        r"Could not read main on origin \(git was not found\)"):
                herdr_host.release(home, OLD)
            self.assertEqual(herdr_run.hold_reason(deploy), "canary")
            (deploy / ".hold-updates").unlink()
            self.assertEqual(herdr_host.release(home), {
                "held": False, "hold_file": str(deploy / ".hold-updates")})
            self.assertEqual(run.call_count, 2)

    def test_release_keeps_the_hold_if_the_check_time_cannot_be_cleared(self):
        home, deploy = self.home()
        herdr_host.hold(home, "canary")
        (deploy / ".last-update-check").mkdir()
        (deploy / ".last-update-check/blocker").touch()
        with self.assertRaises(OSError), patch.object(herdr_host.subprocess, "run", ls_remote(NEW)):
            herdr_host.release(home, NEW)
        self.assertEqual(herdr_run.hold_reason(deploy), "canary")

    def test_release_of_a_held_host_needs_the_verified_main_revision(self):
        home, deploy = self.home()
        herdr_host.hold(home, "canary")
        checked = deploy / ".last-update-check"
        checked.touch()
        run = ls_remote(NEW)
        with patch.object(herdr_host.subprocess, "run", run):
            with self.assertRaisesRegex(ValueError, "--verified"):
                herdr_host.release(home)
            run.assert_not_called()
            with self.assertRaises(ValueError) as refused:
                herdr_host.release(home, OLD)
            message = str(refused.exception)
            self.assertIn(f"main on origin is {NEW}, not the verified {OLD}. Nothing was changed.",
                          message)
            self.assertIn("newer merge", message)
            self.assertIn("pull request head instead of its merge commit", message)
            self.assertIn(f"Check {NEW} on the canary, then release with --verified {NEW}.", message)
            self.assertNotIn("Another change reached main", message)
            self.assert_git_like_the_launcher(run, deploy / "app", "refs/heads/main")
            self.assertEqual((herdr_run.hold_reason(deploy), checked.exists()), ("canary", True))
            self.assertFalse(herdr_host.release(home, NEW)["held"])
        self.assertEqual((herdr_run.hold_reason(deploy), checked.exists()), (None, False))

    def test_release_keeps_the_hold_when_main_cannot_be_read(self):
        home, deploy = self.home()
        herdr_host.hold(home, "canary")
        offline = "fatal: unable to access 'https://example.test/': Could not resolve host"
        warning = "warning: redirecting to https://example.test/"
        long_error = "error: " + "x" * 400
        for run, cause in (
            (Mock(return_value=subprocess.CompletedProcess([], 128, "", f"\n{offline}\nmore\n")),
             offline),
            (Mock(return_value=subprocess.CompletedProcess(
                [], 128, "", f"{warning}\n{offline}\n")), offline),
            (Mock(return_value=subprocess.CompletedProcess([], 128, "", f"{warning}\n")), warning),
            (Mock(return_value=subprocess.CompletedProcess([], 128, "", long_error)),
             long_error[:300]),
            (Mock(return_value=subprocess.CompletedProcess([], 2, "", "")),
             "no such branch on origin"),
            (Mock(return_value=subprocess.CompletedProcess([], 1, "", "")),
             "git ls-remote exited with code 1"),
            (ls_remote("not-a-revision"), "unexpected git ls-remote output"),
            (Mock(side_effect=subprocess.TimeoutExpired("git", 30)), "git timed out after 30 s"),
            (Mock(side_effect=PermissionError("git")), "PermissionError"),
        ):
            with patch.object(herdr_host.subprocess, "run", run), \
                    self.assertRaises(ValueError) as refused:
                herdr_host.release(home, NEW)
            self.assertEqual(str(refused.exception),
                             f"Could not read main on origin ({cause}). Nothing was changed.")
            self.assertEqual(herdr_run.hold_reason(deploy), "canary")

    def test_verified_release_of_an_unheld_host_checks_main(self):
        home, deploy = self.home()
        checked = deploy / ".last-update-check"
        checked.touch()
        with patch.object(herdr_host.subprocess, "run", ls_remote(NEW)):
            with self.assertRaisesRegex(ValueError, f"main on origin is {NEW}, not the verified {OLD}"):
                herdr_host.release(home, OLD)
        with patch.object(herdr_host.subprocess, "run", Mock(side_effect=FileNotFoundError("git"))):
            with self.assertRaisesRegex(ValueError, "Could not read main on origin"):
                herdr_host.release(home, NEW)
        self.assertTrue(checked.exists())
        with patch.object(herdr_host.subprocess, "run", ls_remote(NEW)):
            self.assertFalse(herdr_host.release(home, NEW)["held"])
        self.assertFalse(checked.exists())

    def assert_git_like_the_launcher(self, run, checkout, ref):
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["git", "-C", str(checkout), "ls-remote", "--exit-code",
                                   "origin", ref])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["env"], {**os.environ, "GIT_TERMINAL_PROMPT": "0"})

    def test_compare_branch_runs_git_like_the_launcher(self):
        home, deploy = self.home()
        checkout = str(deploy / "app-first")
        installed = {"checkout": checkout, "revision": NEW, "tools": {"hc": True}}

        def compare(run):
            argv = ["herdr-host.py", "check", "--compare-branch", "feature", "--home", str(home)]
            output, errors = io.StringIO(), io.StringIO()
            with patch.object(herdr_host, "check", return_value=dict(installed)), \
                    patch.object(herdr_host.subprocess, "run", run), \
                    patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
                try:
                    code = herdr_host.main()
                except SystemExit as stop:
                    code = stop.code
            return code, output.getvalue(), errors.getvalue()

        run = Mock(return_value=subprocess.CompletedProcess(
            [], 0, f"{OLD}\trefs/heads/feature/x/refs/heads/feature\n{NEW}\trefs/heads/feature\n", ""))
        code, output, _ = compare(run)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["remote_revision"], NEW)
        self.assert_git_like_the_launcher(run, checkout, "refs/heads/feature")
        code, _, errors = compare(Mock(return_value=subprocess.CompletedProcess(
            [], 128, "", "fatal: could not read Username\n")))
        self.assertEqual(code, 1)
        self.assertEqual(errors, "Could not read feature on origin "
                                 "(fatal: could not read Username).\n")

    def test_hold_refuses_while_a_receiver_reload_is_pending(self):
        home, deploy = self.home()
        (deploy / ".receiver-reload-pending").touch()
        with self.assertRaises(ValueError) as refused:
            herdr_host.hold(home, "canary")
        message = str(refused.exception)
        for part in ("receiver reload is pending", "Nothing was changed",
                     "also installs the current main",
                     'If it prints "Herdr update check failed", fix that first',
                     "already held, a Herdr command cannot clear the file. Release the host first",
                     f"run /usr/bin/python3 {deploy / 'app/telegram_control.py'} request-restart",
                     'Only if it prints "Restart queued.", delete '
                     f"{deploy / '.receiver-reload-pending'}."):
            self.assertIn(part, message)
        self.assertFalse((deploy / ".hold-updates").exists())
        self.assertTrue(herdr_host.hold_status(home)["receiver_reload_pending"])
        (deploy / ".receiver-reload-pending").unlink()
        self.assertTrue(herdr_host.hold(home, "canary")["held"])

    def test_host_reader_matches_the_launcher(self):
        _, deploy = self.home()
        marker = deploy / ".hold-updates"
        secret = deploy / "secret.txt"
        secret.write_text("private\n")
        cases = (
            lambda: None,
            lambda: marker.write_text("canary\nmore"),
            lambda: marker.write_text(""),
            lambda: marker.symlink_to(secret),
            lambda: os.mkfifo(marker),
            lambda: marker.mkdir(),
        )
        for make in cases:
            make()
            self.assertEqual(herdr_host.hold_reason(deploy), herdr_run.hold_reason(deploy))
            if marker.is_dir() and not marker.is_symlink():
                marker.rmdir()
            else:
                marker.unlink(missing_ok=True)

    def test_status_reads_the_revision_from_the_resolved_release(self):
        home, deploy = self.home()
        run = Mock(return_value=subprocess.CompletedProcess([], 0, OLD + "\n"))
        with patch.object(herdr_host.subprocess, "run", run):
            status = herdr_host.hold_status(home)
        self.assertEqual(run.call_args.args[0][2], str(deploy / "app-first"))
        self.assertEqual((status["release"], status["revision"]), (str(deploy / "app-first"), OLD))

    def test_hold_release_and_status(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory).resolve()
            deploy = home / ".local/share/telegram-control"
            checkout = deploy / "app-first"
            checkout.mkdir(parents=True)
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME="", XDG_DATA_HOME="",
                       GIT_CONFIG_GLOBAL=os.devnull)
            for args in (("init", "-q", "-b", "main"),
                         ("-c", "user.name=t", "-c", "user.email=t@example.test",
                          "commit", "-q", "--allow-empty", "-m", "first"),
                         ("remote", "add", "origin", str(checkout))):
                subprocess.run(["git", "-C", str(checkout), *args], check=True, env=env)
            revision = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"],
                                               text=True).strip()
            install_launcher(home, deploy, checkout.name)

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
            status = json.loads(host("hold-status").stdout)
            self.assertEqual(status["reason"], "canary is slam-bot")
            self.assertIn("submitted before the hold still runs", status["note"])

            (deploy / ".last-update-check").touch()
            for args in ((), ("--verified", "c" * 40)):
                refused = host("release", *args, check=False)
                self.assertEqual(refused.returncode, 1)
                self.assertIn("Nothing was changed", refused.stderr)
                self.assertTrue((deploy / ".hold-updates").exists())
            for bad in ("abc", revision.upper()[:39], "z" * 40):
                self.assertEqual(host("release", "--verified", bad, check=False).returncode, 2)
            self.assertEqual(host("hold-status", "--verified", revision, check=False).returncode, 2)
            self.assertFalse(json.loads(host("release", "--verified", revision).stdout)["held"])
            self.assertFalse((deploy / ".hold-updates").exists())
            self.assertFalse((deploy / ".last-update-check").exists())
            self.assertEqual(host("release").returncode, 0)

            self.assertEqual(host("hold", check=False).returncode, 2)
            self.assertEqual(host("hold", "  ", check=False).returncode, 2)
            host("hold", "still held")
            for reason in ("why", "", "  "):
                self.assertEqual(host("release", reason, check=False).returncode, 2)
                self.assertEqual(host("hold-status", reason, check=False).returncode, 2)
            self.assertEqual(herdr_run.hold_reason(deploy), "still held")

            (deploy / ".receiver-reload-pending").touch()
            refused = host("hold", "another reason", check=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("receiver reload is pending", refused.stderr)
            self.assertEqual(herdr_run.hold_reason(deploy), "still held")
            (home / ".local/bin/herdr-telegram").unlink()
            refused = host("release", check=False)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("No installed Herdr launcher", refused.stderr)
            self.assertEqual(herdr_run.hold_reason(deploy), "still held")


if __name__ == "__main__":
    unittest.main()

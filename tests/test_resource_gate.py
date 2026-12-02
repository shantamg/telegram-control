import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"
SPEC = importlib.util.spec_from_file_location("resource_gate", GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

RELAXED = {"cpu_pressure_pct": 101, "load_per_cpu": 10_000, "min_mem_available_pct": 0, "max_disk_used_pct": 101}
OVERLOADED = {**RELAXED, "cpu_pressure_pct": -1, "load_per_cpu": -1}


class ClassifyTest(unittest.TestCase):
    CASES = {
            "git status && cat package.json | grep jest": None,
            "rg tsc src/": None,
            "ls node_modules/.bin/jest": None,
            "npm run dev": None,
            "npx jest": "heavy",
            "cd app && pnpm test": "heavy",
            "CI=1 npx --yes vitest run": "heavy",
            "timeout 600 npx tsc --noEmit": "heavy",
            "./node_modules/.bin/tsc -b": "heavy",
            "pnpm --filter web run typecheck": "heavy",
            "npm run test:unit": "heavy",
            "pnpm install": "heavy",
            "python3 -m pytest": "heavy",
            "python3 synth/train_cnn.py --epochs 3": "heavy",
            "blender -b scene.blend -t 4": "heavy",
            "npx jest src/foo.test.ts": "narrow",
            "npm test -- src/a.spec.tsx": "narrow",
            "pytest tests/test_x.py::test_one": "narrow",
            "gate run 'npx jest'": "gated",
            "gate run --wait -- pnpm test && git push": "gated",
            "gate run -- npx jest && npm run build": "heavy",
            "systemd-run --user ./launch_full.sh": "job",
            "bash -lc 'cd x && npx tsc'": "heavy",
            "hc exec --on mmc-bot 'cd akasha && npm test'": "remote-heavy",
            "hc exec --on mmc-bot 'uptime'": None,
            "hc run --bg --on mmc-bot claude 'do things'": "spawn",
            "herdr-spawn --name x -- 'task'": "gated",
            "git -C repo worktree add ../wt -b feat": "disk",
            "git worktree list": None,
            "# run the suite\nnpm test": "heavy",
            "python3 - <<'EOF'\nsubprocess.run(['systemd-run', 'x'])\nnpm test\nEOF": None,
            "cat > f <<EOF\nnpx jest\nEOF\nnpm test": "heavy",
            "cat >> notes.md <<'EOF'\nstarts `systemd-run --user --scope` after a probe\nEOF": None,
            "nice -n 10 npm test": "heavy",
            "env -u CI npx jest": "heavy",
            "flock -w 10 /tmp/heavy.lock pnpm build": "heavy",
            "echo $(npx tsc --noEmit)": "heavy",
            "out=`npm run build`": "heavy",
            "sh -c -- 'npm test'": "heavy",
            "hc run --bg --on=mmc-bot claude 'task'": "spawn",
            "echo ok\n  npx tsc  # typecheck": "heavy",
            "~/akasha/transcripts-local/2026-12-01/eldon-hannah-shantam/heavy.sh npx jest": "heavy",
            "flock ~/.local/state/lovely/heavy.lock pnpm build": "heavy",
    }

    def test_commands(self):
        for command, expected in self.CASES.items():
            with self.subTest(command=command):
                self.assertEqual(gate.classify(command), expected)


class PrefilterTest(unittest.TestCase):
    def test_prefilter_lets_every_gated_command_reach_python(self):
        with tempfile.TemporaryDirectory() as directory:
            hook = Path(directory) / "hook"
            hook.write_text(gate.hook_script("echo reached"))
            hook.chmod(0o755)
            for command, expected in ClassifyTest.CASES.items():
                call = json.dumps({"tool_input": {"command": command}})
                out = subprocess.run([str(hook)], input=call, capture_output=True, text=True).stdout
                if expected not in (None, "gated"):
                    self.assertIn("reached", out, command)
            quiet = subprocess.run([str(hook)], input='{"tool_input":{"command":"git status"}}',
                                   capture_output=True, text=True).stdout
            self.assertEqual(quiet, "")


class GateProcessTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.env = {**os.environ, "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
                    "HC_TERMINAL_ID": "t9z"}
        self.env.pop("GATE_LEASE", None)
        self.config = root / "config/resource-gate"
        self.config.mkdir(parents=True)
        self.limits(RELAXED, heavy_slots=1)

    def tearDown(self):
        self.directory.cleanup()

    def limits(self, values, **extra):
        (self.config / "config.json").write_text(json.dumps({**values, **extra}))

    def gate(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(GATE), *args], env=self.env, input=stdin,
                              capture_output=True, text=True, timeout=60)

    def hook(self, command):
        result = self.gate("hook", stdin=json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["hookSpecificOutput"] if result.stdout.strip() else None

    def hold_slot(self, seconds="30"):
        holder = subprocess.Popen([sys.executable, str(GATE), "run", "--name", "holder", "--", "sleep", seconds],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 10
        while "holder" not in self.gate("status").stdout:
            self.assertLess(time.time(), deadline, "holder never appeared in status")
            time.sleep(0.1)
        return holder

    def test_light_commands_pass_silently(self):
        self.limits(OVERLOADED)
        for command in ("git status", "cat x | grep y", "sed -i s/a/b/ f"):
            self.assertIsNone(self.hook(command))

    def test_unwrapped_heavy_command_is_redirected_to_gate_run(self):
        decision = self.hook("npx jest")
        self.assertEqual(decision["permissionDecision"], "deny")
        self.assertIn("gate run 'npx jest'", decision["permissionDecisionReason"])

    def test_full_slots_refuse_with_holder_and_wait_command(self):
        holder = self.hold_slot()
        try:
            refused = self.gate("run", "npm test")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("all 1 heavy slots are in use", refused.stderr)
            self.assertIn("t9z", refused.stderr)
            self.assertIn("holder", refused.stderr)
            self.assertIn("gate run --wait 'npm test'", refused.stderr)
            self.assertIn("hc send t9z", refused.stderr)
            hooked = self.hook("npm test")
            self.assertIn("all 1 heavy slots are in use", hooked["permissionDecisionReason"])
        finally:
            holder.kill()
            holder.wait()

    def test_wait_runs_once_the_slot_frees(self):
        holder = self.hold_slot("3")
        started = time.time()
        waited = self.gate("run", "--wait", "--", "echo", "ran")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        self.assertEqual(waited.stdout.strip(), "ran")
        self.assertIn("gate: waiting", waited.stderr)
        self.assertRegex(waited.stderr, r"admitted after \d+s\.")
        self.assertGreater(time.time() - started, 2)
        holder.wait()

    def waiter(self, name, log, env=None, gate_file=GATE):
        return subprocess.Popen([sys.executable, str(gate_file), "run", "--wait", "--name", name, "--",
                                 "sh", "-c", f"echo {name} >> {log}"],
                                env=env or self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def await_status(self, text):
        deadline = time.time() + 10
        while text not in self.gate("status").stdout:
            self.assertLess(time.time(), deadline, f"{text} never appeared in status")
            time.sleep(0.1)

    def test_nested_gate_runs_inside_its_parents_slot(self):
        started = time.time()
        nested = self.gate("run", "--", sys.executable, str(GATE), "run", "--wait", "--max-wait", "6", "--", "echo", "hi")
        self.assertEqual((nested.returncode, nested.stdout.strip()), (0, "hi"), nested.stderr)
        self.assertLess(time.time() - started, 4)

    def test_forged_lease_variable_does_not_bypass_the_gate(self):
        holder = self.hold_slot()
        try:
            forged = subprocess.run([sys.executable, str(GATE), "run", "--", "true"], capture_output=True, text=True,
                                    env={**self.env, "GATE_LEASE": f"heavy-1:{holder.pid}"}, timeout=60)
            self.assertEqual(forged.returncode, gate.REFUSED, forged.stderr)
        finally:
            holder.kill()
            holder.wait()

    def test_plain_run_is_refused_while_others_wait(self):
        holder = self.hold_slot()
        log = Path(self.directory.name) / "order"
        waiter = self.waiter("first", log)
        try:
            self.await_status("wait:heavy")
            holder.kill()
            holder.wait()
            refused = self.gate("run", "--", "true")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("1 earlier request is waiting for a heavy slot", refused.stderr)
            self.assertIn("waiting for a heavy slot", self.hook("npm test")["permissionDecisionReason"])
        finally:
            waiter.kill()
            waiter.communicate()

    def test_oldest_waiter_takes_the_freed_slot(self):
        log = Path(self.directory.name) / "order"
        holder = self.hold_slot("7")
        older = self.waiter("older", log)
        time.sleep(3)
        newer = self.waiter("newer", log)
        holder.wait()
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
        for process in (older, newer):
            process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0)
        self.assertEqual(log.read_text().split(), ["older", "newer"])

    def test_a_stopped_waiter_does_not_hold_the_line(self):
        log = Path(self.directory.name) / "order"
        holder = self.hold_slot("2")
        stopped = self.waiter("stopped", log)
        self.await_status("wait:heavy")
        os.kill(stopped.pid, signal.SIGSTOP)
        newer = self.waiter("newer", log)
        try:
            holder.wait()
            newer.communicate(timeout=gate.STALE_WAIT_S + 30)
            self.assertEqual((newer.returncode, log.read_text().split()), (0, ["newer"]))
        finally:
            os.kill(stopped.pid, signal.SIGCONT)
            stopped.kill()
            stopped.communicate()

    def test_waiter_keeps_its_place_across_a_gate_update(self):
        home = Path(self.directory.name) / "home"
        installed = home / ".local/share/herdr-tools/resource-gate.py"
        installed.parent.mkdir(parents=True)
        installed.write_text(GATE.read_text())
        env = {**self.env, "HOME": str(home)}
        log = Path(self.directory.name) / "order"
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "11"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        older = self.waiter("older", log, env, installed)
        time.sleep(2)
        newer = self.waiter("newer", log, env, installed)
        time.sleep(4)
        installed.write_text(GATE.read_text() + "\n# updated\n")
        for process in (older, newer):
            _, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, err)
            self.assertIn("updated while waiting", err)
        holder.wait()
        self.assertEqual(log.read_text().split(), ["older", "newer"])

    def test_timed_out_waiter_does_not_list_itself(self):
        holder = self.hold_slot()
        try:
            refused = self.gate("run", "--wait", "--max-wait", "1", "--", "true")
            self.assertEqual(refused.returncode, gate.REFUSED)
            self.assertIn("holder", refused.stderr)
            self.assertNotIn("wait:heavy", refused.stderr)
        finally:
            holder.kill()
            holder.wait()

    def test_long_holders_are_flagged(self):
        holder = self.hold_slot()
        try:
            fresh = json.loads(self.gate("status", "--json").stdout)["leases"][0]
            self.assertFalse(fresh["long"])
            self.limits(RELAXED, heavy_slots=1, long_hold_minutes=0.01)
            time.sleep(1)
            lease = json.loads(self.gate("status", "--json").stdout)["leases"][0]
            self.assertTrue(lease["long"])
            self.assertGreaterEqual(lease["age_s"], 1)
            self.assertIn("LONG", self.gate("status").stdout)
            refused = self.gate("run", "--", "true").stderr
            self.assertIn("LONG: held over 0.01m", refused)
            self.assertIn("hc send t9z", refused)
        finally:
            holder.kill()
            holder.wait()

    def test_waiter_continues_on_a_gate_updated_while_it_waits(self):
        home = Path(self.directory.name) / "home"
        installed = home / ".local/share/herdr-tools/resource-gate.py"
        installed.parent.mkdir(parents=True)
        installed.write_text(GATE.read_text())
        env = {**self.env, "HOME": str(home)}
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "8"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(1)
        waiter = subprocess.Popen([sys.executable, str(installed), "run", "--wait", "--", "echo", "ran"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(2)
        installed.write_text(GATE.read_text() + "\n# updated\n")
        out, err = waiter.communicate(timeout=60)
        holder.wait()
        self.assertEqual((waiter.returncode, out.strip()), (0, "ran"), err)
        self.assertIn("updated while waiting", err)

    def test_crashed_holder_lease_is_reclaimed(self):
        holder = self.hold_slot()
        holder.kill()
        holder.wait()
        self.assertNotIn("holder", self.gate("status").stdout)
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)

    def test_overloaded_host_refuses_heavy_and_spawn_but_admits_after_recovery(self):
        self.limits(OVERLOADED)
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
        spawn = self.gate("check", "spawn")
        self.assertEqual(spawn.returncode, gate.REFUSED)
        self.assertIn("gate wait spawn", spawn.stdout)
        self.assertEqual(self.hook("hc run --bg claude 'task'")["permissionDecision"], "deny")
        self.limits(RELAXED)
        self.assertEqual(self.gate("check", "spawn").returncode, 0)
        self.assertIsNone(self.hook("hc run --bg claude 'task'"))

    def test_worktree_add_refused_only_when_disk_is_full(self):
        self.limits(OVERLOADED)
        self.assertIsNone(self.hook("git worktree add ../wt"))
        self.limits({**RELAXED, "max_disk_used_pct": 0})
        refused = self.hook("git worktree add ../wt")["permissionDecisionReason"]
        self.assertIn("disk", refused)
        self.assertIn("git worktree remove", refused)

    def test_run_handles_env_prefix_and_reports_signals_like_a_shell(self):
        ran = self.gate("run", "--", "GREETING=hi", "sh", "-c", "echo $GREETING")
        self.assertEqual((ran.returncode, ran.stdout.strip()), (0, "hi"))
        self.assertEqual(self.gate("run", "--", "sh", "-c", "kill -TERM $$").returncode, 128 + 15)

    def test_systemd_run_is_redirected_without_wrapping_systemd_run(self):
        reason = self.hook("systemd-run --user ./launch_full.sh")["permissionDecisionReason"]
        self.assertIn("gate job <short-name> '<job command>'", reason)
        self.assertNotIn("gate job <short-name> 'systemd-run", reason)

    def test_install_tolerates_null_hooks_and_keeps_other_hooks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"hooks": None, "model": "x"}))
            self.assertTrue(gate.edit_hooks(path, True))
            other = {"matcher": "Write", "hooks": [{"type": "command", "command": "other-hook"}]}
            data = json.loads(path.read_text())
            data["hooks"]["PreToolUse"].insert(0, other)
            path.write_text(json.dumps(data))
            self.assertTrue(gate.edit_hooks(path, False))
            self.assertEqual(json.loads(path.read_text())["hooks"]["PreToolUse"], [other])
            self.assertEqual(json.loads(path.read_text())["model"], "x")

    def test_runaway_watch_hold_refuses_admission_until_it_lifts(self):
        hold = Path(self.directory.name) / "state/resource-gate/hold.flag"
        hold.parent.mkdir(parents=True, exist_ok=True)
        hold.write_text(json.dumps({"reason": "memory 3% available", "until": time.time() + 600, "set_by": "runaway-watch"}))
        refused = self.gate("run", "--", "true")
        self.assertEqual(refused.returncode, gate.REFUSED)
        self.assertIn("hold set by runaway-watch: memory 3% available", refused.stderr)
        self.assertIn("hold set by runaway-watch", self.hook("npm test")["permissionDecisionReason"])
        self.assertEqual(self.gate("check", "spawn").returncode, gate.REFUSED)
        self.assertIn("hold set by runaway-watch", self.gate("status").stdout)
        self.assertIsNone(self.hook("git worktree add ../wt"))  # only the disk limit gates worktrees
        waiter = subprocess.Popen([sys.executable, str(GATE), "run", "--wait", "--", "echo", "ran"], env=self.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        time.sleep(6)
        self.assertIsNone(waiter.poll())  # waiters keep waiting through a hold
        hold.unlink()
        out, err = waiter.communicate(timeout=60)
        self.assertEqual((waiter.returncode, out.strip()), (0, "ran"), err)
        for stale in ({"until": time.time() - 1}, {"until": time.time() + 7200}, {"reason": "no until"}, ["x"]):
            hold.write_text(json.dumps(stale))
            self.assertEqual(self.gate("run", "--", "true").returncode, 0, stale)
        hold.write_text("{not json")
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)

    def test_a_hostile_hold_file_fails_open(self):
        hold = Path(self.directory.name) / "state/resource-gate/hold.flag"
        hold.parent.mkdir(parents=True, exist_ok=True)
        cases = {
            "400-digit until": '{"until": 1' + "0" * 400 + "}",
            "negative huge": '{"until": -1' + "0" * 400 + "}",
            "bool until": '{"until": true}',
            "nan": '{"until": NaN}',
            "oversized": json.dumps({"until": time.time() + 600, "reason": "x" * 100_000}),
        }
        for name, text in cases.items():
            with self.subTest(name):
                hold.write_text(text)
                run = self.gate("run", "--", "true")
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertNotIn("Traceback", run.stderr)
        hold.unlink()
        real = hold.with_name("elsewhere.txt")
        real.write_text(json.dumps({"until": time.time() + 600, "reason": "via a link"}))
        os.symlink(real, hold)
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)  # a symlink is not followed

    def test_a_hold_written_for_more_than_an_hour_never_becomes_active(self):
        """A far-future `until` would otherwise turn on in its last hour; `until` minus the file's mtime must be
        at most an hour."""
        hold = Path(self.directory.name) / "state/resource-gate/hold.flag"
        hold.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        hold.write_text(json.dumps({"reason": "written long ago", "until": now + 600, "set_by": "runaway-watch"}))
        os.utime(hold, (now - 9000, now - 9000))  # written 2.5 h ago for 2h40m
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        os.utime(hold, (now - 60, now - 60))  # written a minute ago for 11 min
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)

    def test_kill_switch_passes_everything(self):
        self.limits(OVERLOADED)
        self.gate("off", "testing")
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        self.gate("on")
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)


if __name__ == "__main__":
    unittest.main()

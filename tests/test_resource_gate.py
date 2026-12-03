import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"
SPEC = importlib.util.spec_from_file_location("resource_gate", GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

RELAXED = {"cpu_pressure_pct": 101, "load_per_cpu": 10_000, "min_mem_available_pct": 0, "max_disk_used_pct": 101,
           "mem": {"admit_gb": {"heavy": 0, "job": 0}}}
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
            self.assertIn("To queue instead, run the same gate command again with --wait added (keep any --mem).", refused.stderr)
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

    def test_run_accepts_mem_and_mem_report_runs(self):
        self.gate("off", "parse only")  # off: gate run execs the command, so real memory plays no part
        ran = self.gate("run", "--mem", "2G", "--", "echo", "hi")
        self.assertEqual((ran.returncode, ran.stdout.strip()), (0, "hi"), ran.stderr)
        self.gate("on")
        self.assertEqual(self.gate("run", "--mem", "lots", "--", "true").returncode, 2)
        for args in (("run", "--mem", "0", "--", "true"), ("run", "--mem=-1G", "--", "true"),
                     ("job", "--mem", "0", "render", "true"), ("job", "--mem=-2G", "render", "true")):
            with self.subTest(args=args):
                refused = self.gate(*args)
                self.assertEqual(refused.returncode, 2)
                self.assertIn("--mem must be a size above 0, such as 10G", refused.stderr)
        self.assertEqual(self.gate("mem-report").returncode, 0)
        for action in ("run", "job"):
            self.assertIn("memory to reserve before starting; also a hard limit when mem_enforce is on",
                          " ".join(self.gate(action, "--help").stdout.split()))

    def test_a_waiting_run_shows_its_command_redacted_and_runs_it_unchanged(self):
        holder = self.hold_slot("4")
        out = Path(self.directory.name) / "out"
        waiter = subprocess.Popen([sys.executable, str(GATE), "run", "--wait", "--name", "deployer", "--",
                                   "sh", "-c", f"echo deploy --token abc123 > {out}"],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.await_status("deployer")
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        [marker] = state.glob("wait-*.json")
        shown = [self.gate("status").stdout, self.gate("status", "--json").stdout, marker.read_text()]
        self.assertIn("--token ***", shown[0])
        self.assertEqual([text for text in shown if "abc123" in text], [])
        _, err = waiter.communicate(timeout=60)
        holder.wait()
        self.assertEqual(waiter.returncode, 0, err)
        self.assertEqual(out.read_text(), "deploy --token abc123\n")

    def test_kill_switch_passes_everything(self):
        self.limits(OVERLOADED)
        self.gate("off", "testing")
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        self.gate("on")
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)


GiB = 2**30
FAKE_SYSTEMD_RUN = """#!/bin/sh
printf '%s\\n' "$@" >> "$SYSTEMD_RUN_LOG"
case " $* " in *" -- "*) ;; *) exit 0 ;; esac
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""


class MemoryTest(unittest.TestCase):
    """Memory admission, limits and peaks against fake /proc and cgroup files; no real cgroup or systemd is touched."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        relative = "user.slice/user-1000.slice/user@1000.service/gate.slice/run-x.scope"
        self.scope = self.root / "cgroup" / relative
        self.scope.mkdir(parents=True)
        (self.root / "self-cgroup").write_text(f"0::/{relative}\n")
        (self.root / "slices").mkdir()
        (self.root / "slices/gate.slice").write_text("")
        (self.root / "config").mkdir()
        self.meminfo = self.root / "meminfo"
        self.set_available(16)
        (self.root / "oom_score_adj").write_text("0\n")
        self.cgroup_files()
        self.cfg = gate.config({key: value for key, value in RELAXED.items() if key != "mem"})
        self.state = self.root / "state"
        for name, value in (("LINUX", True), ("STATE", self.state), ("MEMINFO", self.meminfo),
                            ("CGROUP_ROOT", self.root / "cgroup"), ("PROC_SELF_CGROUP", self.root / "self-cgroup"),
                            ("SLICE_DIR", self.root / "slices"), ("CONFIG", self.root / "config"),
                            ("OFF", self.root / "config/off"), ("OOM_SCORE_ADJ", self.root / "oom_score_adj")):
            patch = mock.patch.object(gate, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def set_available(self, gb, total_gb=32):
        self.meminfo.write_text(f"MemTotal: {int(total_gb * 2**20)} kB\nMemFree: 1 kB\nMemAvailable: {int(gb * 2**20)} kB\n")

    def cgroup_files(self, current=GiB, peak=2 * GiB, oom_kill=0):
        (self.scope / "memory.current").write_text(f"{current}\n")
        if peak is None:
            (self.scope / "memory.peak").unlink(missing_ok=True)
        else:
            (self.scope / "memory.peak").write_text(f"{peak}\n")
        (self.scope / "memory.events").write_text(f"low 0\nhigh 3\nmax 9\noom 2\noom_kill {oom_kill}\noom_group_kill 0\n")

    def sidecar(self, pid=4242, **numbers):
        path = self.state / "scopes" / f"{pid}.json"
        gate.write_json(path, {"cgroup": str(self.scope), **numbers})
        return path

    def fake_systemd(self, fail_on=None):
        calls = []

        def run(args, **_kwargs):
            calls.append(list(args))
            failed = fail_on is not None and any(fail_on in arg for arg in args)
            return subprocess.CompletedProcess(args, 1 if failed else 0)

        for patch in (mock.patch.object(gate.shutil, "which", return_value="/usr/bin/systemd-run"),
                      mock.patch.object(gate.subprocess, "run", run)):
            patch.start()
            self.addCleanup(patch.stop)
        return calls

    def in_wrapper(self, sidecar, *command):
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            return gate.inscope(argparse.Namespace(sidecar=str(sidecar), command=["--", *command]))
        finally:
            for signum, handler in saved.items():
                signal.signal(signum, handler)

    def run_gate(self, command, config=None, **options):
        """gate.run in this process, with the relaxed limits (but the default memory reserve) unless given."""
        (self.root / "config/config.json").write_text(json.dumps(
            config or {key: value for key, value in RELAXED.items() if key != "mem"}))
        args = argparse.Namespace(**{"command": ["--", *command], "pool": None, "name": None, "wait": False,
                                     "max_wait": None, "mem": None, **options})
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            with mock.patch.object(gate, "held_by_ancestor", return_value=False):
                return gate.run(args)
        finally:
            for signum, handler in saved.items():
                signal.signal(signum, handler)

    def log_entries(self):
        return [json.loads(line) for line in (self.state / "memory.jsonl").read_text().splitlines()]

    # ------------------------------------------------------------ admission

    def test_memory_reads_meminfo(self):
        self.set_available(8, total_gb=32)
        self.assertEqual(gate.memory(), (25.0, 8 * GiB, 32 * GiB))

    def test_reserve_scales_down_on_a_small_host(self):
        self.set_available(0.45, total_gb=3.8)
        snap = gate.snapshot()
        self.assertEqual(gate.overloads(snap, self.cfg, "heavy"),
                         ["memory 0.4 GB available (a new heavy run reserves 0.5 GB, 12.5% of 3.8 GB RAM)"])
        self.assertEqual(gate.overloads(snap, self.cfg, "job"),
                         ["memory 0.4 GB available (a new job run reserves 1 GB, 25% of 3.8 GB RAM)"])
        self.set_available(1.25, total_gb=3.8)
        snap = gate.snapshot()
        self.assertEqual(gate.overloads(snap, self.cfg, "heavy"), [])
        self.assertEqual(gate.overloads(snap, self.cfg, "job"), [])
        self.assertEqual(gate.overloads(snap, self.cfg, "heavy", 2 * GiB),
                         ["memory 1.2 GB available (a new heavy run reserves 2 GB, --mem)"])

    def test_heavy_and_job_runs_need_their_memory_reserve(self):
        self.set_available(6)
        snap = gate.snapshot()
        self.assertEqual(gate.overloads(snap, self.cfg, "heavy"), [])
        self.assertEqual(gate.overloads(snap, self.cfg, "job"),
                         ["memory 6.0 GB available (a new job run reserves 8 GB, mem.admit_gb.job)"])
        self.assertEqual(gate.overloads(snap, self.cfg, "heavy", 10 * GiB),
                         ["memory 6.0 GB available (a new heavy run reserves 10 GB, --mem)"])
        self.set_available(1)
        snap = gate.snapshot()
        self.assertEqual(gate.overloads(snap, self.cfg, "narrow"), [])
        self.assertEqual(gate.overloads(snap, self.cfg, "spawn"), [])

    def test_exactly_the_minimum_percentage_is_admitted_on_a_mac(self):
        sysctl = {"hw.memsize": b"17179869184\n", "kern.memorystatus_level": b"10\n"}
        with mock.patch.object(gate, "LINUX", False), \
                mock.patch.object(gate.subprocess, "check_output", lambda args, **_kw: sysctl[args[-1]]):
            snap = gate.snapshot()
            self.assertEqual(gate.overloads(snap, {**self.cfg, "min_mem_available_pct": 10}, "heavy"), [])
            self.assertEqual(gate.overloads(snap, {**self.cfg, "min_mem_available_pct": 10.5}, "heavy"),
                             ["memory 10% available (limit 10.5%)"])

    def test_memory_reserve_is_a_no_op_off_linux(self):
        snap = {**gate.snapshot(), "mem_available_gb": 0.5, "mem_available_bytes": GiB // 2, "mem_available_pct": 50.0}
        self.assertNotEqual(gate.overloads(snap, self.cfg, "heavy"), [])  # the same snapshot is refused on Linux
        with mock.patch.object(gate, "LINUX", False):
            self.assertEqual(gate.overloads(snap, self.cfg, "heavy", 10 * GiB), [])
            self.assertEqual(gate.overloads(snap, self.cfg, "job"), [])

    def test_memory_refusal_states_numbers_and_options(self):
        self.set_available(2)
        with mock.patch.object(gate, "busiest", return_value=[]):
            text = gate.refusal("heavy", gate.overloads(gate.snapshot(), self.cfg, "heavy"), "npm test", self.cfg)
        self.assertIn("gate: heavy work refused on", text)
        self.assertIn("memory 2.0 GB available (a new heavy run reserves 4 GB, mem.admit_gb.heavy)", text)
        self.assertIn("2.0 GB memory available", text)
        self.assertIn("gate run --wait 'npm test'", text)

    def test_waiter_keeps_waiting_until_memory_frees(self):
        self.set_available(2)
        record = gate.lease_record("heavy", "waiter", "npm test")
        fd, reasons = gate.admit("heavy", record, self.cfg)
        self.assertIsNone(fd)
        polls = []

        def sleep(_seconds):
            polls.append(1)
            if len(polls) == 2:
                self.set_available(12)

        err = io.StringIO()
        with mock.patch.object(gate.time, "sleep", sleep), contextlib.redirect_stderr(err):
            fd = gate.wait_for("heavy", record, self.cfg, reasons, None)
        self.assertIsNotNone(fd)
        os.close(fd)
        self.assertEqual(len(polls), 2)
        self.assertIn("a new heavy run reserves 4 GB", err.getvalue())

    def test_config_merges_and_parses_memory_settings(self):
        self.assertFalse(gate.DEFAULTS["mem_enforce"])
        self.assertEqual(gate.config({"mem": {"job": "6G"}})["mem"],
                         {"job": 6 * GiB, "heavy": None, "narrow": None, "swap_max": GiB, "max_reserve_share": 0.5,
                          "admit_gb": {"heavy": 4.0, "job": 8.0}, "admit_share": {"heavy": 0.125, "job": 0.25}})
        self.assertEqual(gate.config({"mem": {"admit_gb": {"job": 12, "heavy": "2G"}}})["mem"]["admit_gb"],
                         {"heavy": 2.0, "job": 12.0})
        for value, gb in (("4", 4.0), (4, 4.0), ("4G", 4.0), ("1.5", 1.5), ("512M", 0.5)):
            with self.subTest(value=value):
                self.assertEqual(gate.config({"mem": {"admit_gb": {"heavy": value}}})["mem"]["admit_gb"]["heavy"], gb)

    def test_bad_memory_config_falls_back_to_defaults_with_one_warning(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = gate.config({"mem_enforce": "yes", "mem": {"job": "lots", "swap_max": [1], "max_reserve_share": 3,
                                                             "admit_gb": {"heavy": "x"}, "admit_share": 0.2}})
        self.assertEqual(cfg["mem"], gate.config({})["mem"])
        self.assertIs(cfg["mem_enforce"], False)
        self.assertEqual(len(err.getvalue().splitlines()), 1)
        for name in ("mem_enforce", "mem.job", "mem.swap_max", "mem.max_reserve_share", "mem.admit_gb.heavy",
                     "mem.admit_share"):
            self.assertIn(name, err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.config({"mem": "8G"})["mem"], gate.config({})["mem"])
        (self.root / "config/config.json").write_text(json.dumps({**RELAXED, "mem": {"admit_gb": "x"}}))
        with contextlib.redirect_stderr(io.StringIO()), mock.patch.object(gate.shutil, "which", return_value=None):
            self.assertEqual(self.run_gate(["true"], config={**RELAXED, "mem": {"admit_gb": "x"}}), 0)

    def test_memory_sizes(self):
        self.assertEqual(gate.mem_size("8G"), 8 * GiB)
        self.assertEqual(gate.mem_size("10g"), 10 * GiB)
        self.assertEqual(gate.mem_size("1.5G"), 3 * GiB // 2)
        self.assertEqual(gate.mem_size("512M"), 512 * 2**20)
        self.assertEqual(gate.mem_size("1048576"), 2**20)
        self.assertEqual(gate.fmt_size(8 * GiB), "8G")
        self.assertEqual(gate.fmt_size(int(1.46 * GiB)), "1.5G")
        self.assertEqual(gate.fmt_size(300 * 2**20), "300M")
        for bad in ("lots", "", "-1G", "8X"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                gate.mem_size(bad)

    # ------------------------------------------------------------ limits

    def test_job_scope_gets_the_limit_only_when_enforced(self):
        calls = self.fake_systemd()
        sidecar = self.state / "scopes/1.json"
        wrapper = [sys.executable, str(GATE), "inscope", str(sidecar), "--", "blender", "-b"]
        argv, limit = gate.low_priority(["blender", "-b"], "job", gate.run_limit(self.cfg, "job", None), sidecar)
        self.assertIsNone(limit)
        self.assertIn("--slice=gate-background.slice", argv)
        self.assertFalse(any("Memory" in arg for arg in argv))
        self.assertEqual(argv[argv.index("--") + 1:], wrapper)
        enforced = {**self.cfg, "mem_enforce": True}
        self.assertEqual(enforced["mem"]["swap_max"], GiB)
        self.assertFalse(hasattr(gate, "swap_limit"))
        argv, limit = gate.low_priority(["blender", "-b"], "job", gate.run_limit(enforced, "job", None), sidecar,
                                        enforced["mem"]["swap_max"])
        self.assertEqual(limit, 8 * GiB)
        properties = ["-p", f"MemoryMax={8 * GiB}", "-p", f"MemoryHigh={7 * GiB}", "-p", "OOMPolicy=stop",
                      "-p", f"MemorySwapMax={GiB}"]
        self.assertEqual(argv[argv.index("--") - 8:argv.index("--")], properties)
        self.assertEqual(calls[-1][-9:], [*properties, "true"])
        self.assertIsNone(gate.run_limit(enforced, "heavy", None))
        argv, limit = gate.low_priority(["npm", "test"], "heavy", gate.run_limit(self.cfg, "heavy", None), sidecar,
                                        enforced["mem"]["swap_max"])
        self.assertFalse(any("Swap" in arg for arg in argv))
        argv, limit = gate.low_priority(["npm", "test"], "heavy", gate.run_limit(enforced, "heavy", 10 * GiB), sidecar)
        self.assertEqual(limit, 10 * GiB)
        self.assertIn("--slice=gate.slice", argv)
        self.assertIn(f"MemoryMax={10 * GiB}", argv)
        self.assertIsNone(gate.run_limit(self.cfg, "heavy", 10 * GiB))

    def test_unsupported_limit_runs_scoped_without_it_and_says_so(self):
        self.fake_systemd(fail_on="MemoryMax=")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            argv, limit = gate.low_priority(["blender"], "job", 8 * GiB, self.state / "scopes/1.json")
        self.assertIsNone(limit)
        self.assertEqual(argv[0], "systemd-run")
        self.assertFalse(any("Memory" in arg for arg in argv))
        self.assertIn("could not apply the 8G memory limit", err.getvalue())

    def test_limit_without_oom_policy_support_keeps_memory_max(self):
        self.fake_systemd(fail_on="OOMPolicy=")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            argv, limit = gate.low_priority(["blender"], "job", 8 * GiB, self.state / "scopes/1.json", GiB)
        self.assertEqual(limit, 8 * GiB)
        self.assertIn(f"MemoryMax={8 * GiB}", argv)
        self.assertIn(f"MemorySwapMax={GiB}", argv)
        self.assertNotIn("OOMPolicy=stop", argv)
        self.assertEqual(err.getvalue(), "")

    def test_limit_without_swap_property_support_keeps_the_rest(self):
        self.fake_systemd(fail_on="MemorySwapMax=")
        with contextlib.redirect_stderr(io.StringIO()):
            argv, limit = gate.low_priority(["blender"], "job", 8 * GiB, self.state / "scopes/1.json", GiB)
        self.assertEqual(limit, 8 * GiB)
        self.assertIn("OOMPolicy=stop", argv)
        self.assertFalse(any("Swap" in arg for arg in argv))

    def test_memory_features_are_no_ops_on_macos(self):
        self.fake_systemd()
        lease = {**gate.lease_record("heavy", "app", "npm test"), "slot": 1}
        gate.write_json(self.state / "heavy-1.json", lease)
        self.sidecar(pid=lease["pid"])
        with mock.patch.object(gate, "LINUX", False):
            self.assertEqual(gate.low_priority(["npm", "test"], "job", 8 * GiB, self.state / "scopes/1.json"),
                             (["npm", "test"], None))
            self.assertFalse(any("G " in line for line in gate.holder_lines([lease], self.cfg)))

    # ------------------------------------------------------------ wrapper and peaks

    def test_wrapper_records_its_scopes_peak_and_oom_kills(self):
        self.cgroup_files(peak=3 * GiB, oom_kill=1)
        sidecar = self.state / "scopes/1.json"
        self.assertEqual(self.in_wrapper(sidecar, "sh", "-c", "exit 3"), 3)
        self.assertEqual(json.loads(sidecar.read_text()),
                         {"cgroup": str(self.scope), "peak_bytes": 3 * GiB, "oom_kill": 1})

    def test_wrapper_makes_the_command_the_oom_killers_first_choice(self):
        self.assertEqual(self.in_wrapper(self.state / "scopes/1.json", "true"), 0)
        self.assertEqual((self.root / "oom_score_adj").read_text().strip(), "100")
        (self.root / "oom_score_adj").write_text("950\n")
        self.in_wrapper(self.state / "scopes/1.json", "true")
        self.assertEqual((self.root / "oom_score_adj").read_text().strip(), "1000")
        (self.root / "oom_score_adj").write_text("0\n")
        with mock.patch.object(gate, "LINUX", False):
            self.in_wrapper(self.state / "scopes/1.json", "true")
        self.assertEqual((self.root / "oom_score_adj").read_text().strip(), "0")

    def test_wrapper_without_memory_peak_records_none_and_reports_signals_like_a_shell(self):
        self.cgroup_files(peak=None)
        sidecar = self.state / "scopes/1.json"
        self.assertEqual(self.in_wrapper(sidecar, "sh", "-c", "kill -TERM $$"), 128 + 15)
        self.assertIsNone(json.loads(sidecar.read_text())["peak_bytes"])
    def test_finished_run_logs_its_peak(self):
        sidecar = self.sidecar(peak_bytes=2 * GiB, oom_kill=0)
        record = gate.lease_record("heavy", "app", "npm test")
        self.assertEqual(gate.finish_run(record, "npm test", sidecar, 1, time.time() - 5, None), 1)
        self.assertFalse(sidecar.exists())
        [entry] = self.log_entries()
        self.assertEqual(set(entry), {"ts", "host", "pool", "terminal", "cwd", "command", "peak_bytes",
                                      "duration_s", "exit", "limit_bytes", "oom_kill"})
        self.assertEqual((entry["pool"], entry["command"], entry["peak_bytes"], entry["exit"], entry["cwd"]),
                         ("heavy", "npm test", 2 * GiB, 1, os.getcwd()))
        self.assertAlmostEqual(entry["duration_s"], 5, delta=1)

    def test_memory_kill_is_reported_neutrally_and_keeps_the_exit_status(self):
        for limit, line in ((8 * GiB, "gate: a process in npm test was killed for memory (peak 8G, limit 8G)."),
                            (None, "gate: a process in npm test was killed for memory (peak 8G).")):
            with self.subTest(limit=limit):
                sidecar = self.sidecar(peak_bytes=8 * GiB, oom_kill=1)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = gate.finish_run(gate.lease_record("heavy", "app", "npm test"), "npm test", sidecar, 137,
                                           time.time(), limit)
                self.assertEqual((code, err.getvalue().strip()), (137, line))
        self.assertEqual([entry["oom_kill"] for entry in self.log_entries()], [1, 1])
        self.assertFalse(hasattr(gate, "MEM_KILLED"))

    def test_refusal_and_waiter_timeout_say_what_to_do_in_words(self):
        self.set_available(2, total_gb=32)
        for options, advice in (({}, gate.QUEUE_AGAIN), ({"wait": True, "max_wait": 0.01}, gate.WAIT_LONGER)):
            with self.subTest(**options):
                err = io.StringIO()
                with mock.patch.object(gate.time, "sleep", lambda _s: None), contextlib.redirect_stderr(err):
                    self.assertEqual(self.run_gate(["npm test"], mem=10 * GiB, **options), gate.REFUSED)
                self.assertIn(advice, err.getvalue())
                self.assertNotIn("gate run --wait 'npm test'", err.getvalue())
        self.assertIn("--wait added (keep any --mem)", gate.QUEUE_AGAIN)
        self.assertFalse(hasattr(gate, "gate_command"))
    def test_run_without_a_scope_logs_nothing(self):
        record = gate.lease_record("heavy", "app", "npm test")
        self.assertEqual(gate.finish_run(record, "npm test", self.state / "scopes/9.json", 0, time.time(), None), 0)
        self.assertFalse((self.state / "memory.jsonl").exists())

    def test_peak_log_is_trimmed(self):
        with mock.patch.object(gate, "MEM_LOG_MAX", 2000):
            for index in range(60):
                gate.log_peak({"n": index, "pad": "x" * 40})
        entries = self.log_entries()
        self.assertLess((self.state / "memory.jsonl").stat().st_size, 2100)
        self.assertEqual(entries[-1]["n"], 59)
        self.assertNotEqual(entries[0]["n"], 0)

    def test_mem_report_prints_percentiles_per_command(self):
        for peak in range(1, 21):
            gate.log_peak({"cwd": "/w/app", "command": "npm test", "pool": "heavy", "peak_bytes": peak * GiB})
        for peak in (1, 3):
            gate.log_peak({"cwd": "/w/app", "command": "npx tsc", "pool": "heavy", "peak_bytes": peak * GiB})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.mem_report(argparse.Namespace(top=20)), 0)
        lines = out.getvalue().splitlines()
        npm = next(line for line in lines if "npm test" in line)
        tsc = next(line for line in lines if "npx tsc" in line)
        self.assertEqual(npm.split()[:4], ["20", "10G", "19G", "20G"])
        self.assertEqual(tsc.split()[:4], ["2", "1G", "3G", "3G"])
        self.assertLess(lines.index(npm), lines.index(tsc))

    def test_status_shows_each_leases_current_memory(self):
        self.cgroup_files(current=3 * GiB // 2)
        lease = {**gate.lease_record("heavy", "app", "npm test"), "slot": 1}
        gate.write_json(self.state / "heavy-1.json", lease)
        self.sidecar(pid=lease["pid"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gate.status(argparse.Namespace(json=False))
        self.assertRegex(out.getvalue(), r"heavy-1 .* 1\.5G  npm test")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            gate.status(argparse.Namespace(json=True))
        self.assertEqual(json.loads(out.getvalue())["leases"][0]["mem_bytes"], 3 * GiB // 2)

    def test_job_passes_mem_to_its_waiting_run(self):
        calls = self.fake_systemd()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stdout(io.StringIO()):
            gate.job(argparse.Namespace(name="render", command=["--", "blender", "-b"], mem=10 * GiB))
        inner = calls[0][calls[0].index("--") + 1:]
        self.assertEqual(inner[inner.index("--mem"):inner.index("--mem") + 2], ["--mem", str(10 * GiB)])
        self.assertEqual(inner[-3:], ["--", "blender", "-b"])

    # ------------------------------------------------------------ review fixes

    def test_impossible_reserve_is_refused_without_queueing(self):
        self.set_available(30, total_gb=32)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_gate(["true"], mem=64 * GiB, wait=True), gate.REFUSED)
        self.assertIn("reserves 64G of memory (--mem) and the host has 32G in all", err.getvalue())
        self.assertEqual(list(self.state.glob("wait-*.json")), [])
        calls = self.fake_systemd()
        err = io.StringIO()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            code = gate.job(argparse.Namespace(name="render", command=["--", "blender"], mem=64 * GiB))
        self.assertEqual((code, calls), (gate.REFUSED, []))
        self.assertIn("could never start", err.getvalue())

    def test_unwritable_sidecar_does_not_stop_the_command(self):
        (self.root / "a-file").write_text("")
        self.assertEqual(self.in_wrapper(self.root / "a-file/1.json", "sh", "-c", "exit 3"), 3)

    def test_failed_log_write_keeps_the_exit_code_and_cleans_up(self):
        (self.state / "memory.jsonl").mkdir(parents=True)

        def launch_in_scope(argv, _pool, _limit, sidecar, _swap=None, _description=None):
            gate.write_json(sidecar, {"cgroup": None, "peak_bytes": GiB, "oom_kill": 0})  # as the wrapper would
            return [*argv], None

        scoped = mock.patch.object(gate, "low_priority", launch_in_scope)
        with scoped, mock.patch.object(gate, "log_peak", wraps=gate.log_peak) as log_peak:
            self.assertEqual(self.run_gate(["sh", "-c", "exit 3"]), 3)
        log_peak.assert_called_once()
        self.assertEqual(list(self.state.glob("heavy-*.json")), [])
        with scoped, mock.patch.object(gate, "finish_run", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.run_gate(["true"])
        self.assertEqual(list(self.state.glob("heavy-*.json")), [])

    def test_every_linux_fallback_without_the_limit_warns(self):
        sidecar = self.state / "scopes/1.json"
        for case, setup in (("no launcher", lambda: mock.patch.object(gate.shutil, "which", return_value=None)),
                            ("no slice", lambda: mock.patch.object(gate, "SLICE_DIR", self.root / "missing")),
                            ("every probe refused", lambda: mock.patch.object(
                                gate, "scope_works", return_value=False))):
            with self.subTest(case=case):
                err = io.StringIO()
                with mock.patch.object(gate.shutil, "which", return_value="/usr/bin/systemd-run"), setup(), \
                        contextlib.redirect_stderr(err):
                    self.assertEqual(gate.low_priority(["blender"], "job", 8 * GiB, sidecar), (["blender"], None))
                self.assertIn("could not apply the 8G memory limit", err.getvalue())

    def test_job_start_says_the_limit_is_requested(self):
        self.fake_systemd()
        (self.root / "config/config.json").write_text(json.dumps({"mem_enforce": True}))
        out = io.StringIO()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stdout(out):
            gate.job(argparse.Namespace(name="render", command=["--", "blender"], mem=None))
        self.assertIn("memory limit 8G requested", out.getvalue())

    def test_swap_max_zero_is_kept(self):
        self.fake_systemd()
        self.assertEqual(gate.config({"mem": {"swap_max": 0}})["mem"]["swap_max"], 0)
        argv, _limit = gate.low_priority(["blender"], "job", 8 * GiB, self.state / "scopes/1.json", 0)
        self.assertIn("MemorySwapMax=0", argv)

    def test_slow_systemd_probe_falls_back_with_the_warning(self):
        def slow(args, **_kwargs):
            raise subprocess.TimeoutExpired(args, 10)

        err = io.StringIO()
        with mock.patch.object(gate.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(gate.subprocess, "run", slow), contextlib.redirect_stderr(err):
            self.assertEqual(gate.low_priority(["blender"], "job", 8 * GiB, self.state / "scopes/1.json", GiB),
                             (["blender"], None))
        self.assertIn("could not apply the 8G memory limit", err.getvalue())

    def test_kill_switch_passes_jobs_with_any_reserve(self):
        self.set_available(30, total_gb=32)
        gate.OFF.write_text("testing\n")
        calls = self.fake_systemd()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.job(argparse.Namespace(name="render", command=["--", "blender"], mem=64 * GiB)), 0)
        self.assertEqual(len(calls), 1)

    def test_mem_reserve_above_the_ceiling_is_refused_at_once(self):
        self.set_available(31, total_gb=32)
        message = gate.never_fits(self.cfg, "heavy", 30 * GiB)
        self.assertIn("reserves 30G of memory (--mem), more than mem.max_reserve_share (50%) of the host's 32G", message)
        self.assertIn("Ask for less with --mem, at most 16G", message)
        self.assertIsNone(gate.never_fits(self.cfg, "heavy", 16 * GiB))
        self.assertIsNone(gate.never_fits(gate.merged(self.cfg, {"mem": {"max_reserve_share": 0.95}}), "heavy", 30 * GiB))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(self.run_gate(["true"], mem=30 * GiB, wait=True), gate.REFUSED)
        self.assertIn("mem.max_reserve_share", err.getvalue())
        self.assertEqual(list(self.state.glob("wait-*.json")), [])

    def test_min_memory_percentage_compares_unrounded(self):
        self.set_available(3.1872, total_gb=32)
        cfg = {**self.cfg, "min_mem_available_pct": 10}
        self.assertEqual(gate.overloads(gate.snapshot(), cfg, "narrow"), ["memory 9.9% available (limit 10%)"])

    def test_admission_compares_unrounded_memory(self):
        self.set_available(3.96, total_gb=32)
        self.assertEqual(gate.overloads(gate.snapshot(), self.cfg, "heavy"),
                         ["memory 3.9 GB available (a new heavy run reserves 4 GB, mem.admit_gb.heavy)"])

    # ------------------------------------------------------------ follow-up review

    def test_queue_names_a_head_waiter_blocked_on_memory(self):
        head = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (head.kill(), head.wait()))
        reason = "memory 3.0 GB available (a new heavy run reserves 10 GB, --mem)"
        gate.write_json(self.state / f"wait-{head.pid}.json",
                        {**gate.lease_record("heavy", "head", "npm test"), "pid": head.pid, "pool": "wait:heavy",
                         "started": time.time() - 60, "reasons": [reason]})
        fd, reasons = gate.admit("heavy", gate.lease_record("heavy", "newer", "npx tsc"), self.cfg)
        self.assertIsNone(fd)
        self.assertEqual(reasons, [f"1 earlier request is waiting to start heavy work (first in line: {reason})"])
        gate.write_json(self.state / f"wait-{head.pid}.json",
                        {**gate.lease_record("heavy", "head", "npm test"), "pid": head.pid, "pool": "wait:heavy",
                         "started": time.time() - 60, "reasons": ["2 earlier requests are waiting for a heavy slot"]})
        _fd, reasons = gate.admit("heavy", gate.lease_record("heavy", "newer", "npx tsc"), self.cfg)
        self.assertEqual(reasons, ["1 earlier request is waiting for a heavy slot"])

    def test_waiter_records_why_it_waits(self):
        self.set_available(2)
        record = gate.lease_record("heavy", "waiter", "npm test")
        seen = []

        def sleep(_seconds):
            seen.append(json.loads((self.state / f"wait-{os.getpid()}.json").read_text()).get("reasons"))
            raise KeyboardInterrupt

        with mock.patch.object(gate.time, "sleep", sleep), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(KeyboardInterrupt):
                gate.wait_for("heavy", record, self.cfg, ["memory 2.0 GB available (x)"], None)
        self.assertEqual(seen, [["memory 2.0 GB available (x)"]])

    def test_turning_the_gate_off_releases_waiters(self):
        self.set_available(2)
        record = gate.lease_record("heavy", "waiter", "npm test")

        def sleep(_seconds):
            gate.OFF.write_text("testing\n")

        with mock.patch.object(gate.time, "sleep", sleep), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.wait_for("heavy", record, self.cfg, ["x"], None), gate.TURNED_OFF)
        self.assertEqual(list(self.state.glob("wait-*.json")), [])
        with mock.patch.object(gate, "wait_for", return_value=gate.TURNED_OFF), \
                mock.patch.object(gate.os, "execvp", side_effect=SystemExit(9)) as execvp, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                self.run_gate(["npm", "test"], wait=True)
        execvp.assert_called_once_with("npm", ["npm", "test"])

    def test_stale_sidecar_is_ignored_and_removed(self):
        self.sidecar(pid=os.getpid(), peak_bytes=8 * GiB, oom_kill=1)
        err = io.StringIO()
        with mock.patch.object(gate.shutil, "which", return_value=None), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_gate(["true"]), 0)
        self.assertNotIn("killed for memory", err.getvalue())
        self.assertFalse((self.state / "memory.jsonl").exists())
        self.assertFalse((self.state / f"scopes/{os.getpid()}.json").exists())

    def test_wrapper_leaves_no_signal_blocked(self):
        self.assertEqual(self.in_wrapper(self.state / "scopes/1.json", "sh", "-c", "kill -HUP $$"), 128 + 1)
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        self.assertFalse(blocked & {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})

    def test_wrapper_restores_the_signal_mask_it_found(self):
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM])
        self.addCleanup(signal.pthread_sigmask, signal.SIG_SETMASK, previous)
        probe = "import signal, sys; sys.exit(5 if signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, []) else 6)"
        self.assertEqual(self.in_wrapper(self.state / "scopes/1.json", sys.executable, "-c", probe), 5)
        blocked = signal.pthread_sigmask(signal.SIG_BLOCK, [])
        self.assertIn(signal.SIGTERM, blocked)
        self.assertFalse(blocked & {signal.SIGINT, signal.SIGHUP})

    def test_wrapper_forwards_signals_to_the_command(self):
        sidecar = self.state / "scopes/1.json"
        script = "trap 'echo got; exit 7' TERM; echo ready; while :; do sleep 0.1; done"
        wrapper = subprocess.Popen([sys.executable, str(GATE), "inscope", str(sidecar), "--", "sh", "-c", script],
                                   stdout=subprocess.PIPE, text=True)
        self.assertEqual(wrapper.stdout.readline().strip(), "ready")
        wrapper.send_signal(signal.SIGTERM)
        out, _ = wrapper.communicate(timeout=20)
        self.assertEqual((wrapper.returncode, out.strip()), (7, "got"))

    def test_wrapper_exit_codes_for_commands_that_cannot_start(self):
        (self.root / "not-executable").write_text("echo hi\n")
        self.assertEqual(self.in_wrapper(self.state / "scopes/1.json", str(self.root / "not-executable")), 126)
        self.assertEqual(self.in_wrapper(self.state / "scopes/1.json", str(self.root / "missing")), 127)

    def test_install_file_replaces_atomically(self):
        target = self.root / "bin/gate.py"
        target.parent.mkdir()
        target.write_text("old\n")
        source = self.root / "new.py"
        source.write_text("new\n")
        with mock.patch.object(gate.os, "replace", wraps=os.replace) as replace:
            gate.install_file(source, target)
        replace.assert_called_once()
        self.assertEqual((target.read_text(), target.stat().st_mode & 0o777), ("new\n", 0o755))
        self.assertEqual(sorted(path.name for path in target.parent.iterdir()), ["gate.py"])

    def test_messages_round_consistently_and_say_what_fits_the_situation(self):
        self.set_available(3.96, total_gb=32)
        snap = gate.snapshot()
        self.assertIn("3.9 GB memory available (12.3%)", gate.describe(snap))
        with mock.patch.object(gate, "busiest", return_value=[]):
            timed_out = gate.refusal("heavy", ["x"], "npm test", self.cfg, gate.WAIT_LONGER)
        self.assertIn(gate.WAIT_LONGER, timed_out)
        self.assertNotIn("--wait added", timed_out)
        sidecar = self.sidecar(peak_bytes=GiB, oom_kill=1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            gate.finish_run(gate.lease_record("heavy", "app", "x"), "make all\nmake test", sidecar, 1, time.time(), None)
        self.assertEqual(err.getvalue().strip(), "gate: a process in make all ... was killed for memory (peak 1G).")
        self.fake_systemd()
        out = io.StringIO()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stdout(out):
            gate.job(argparse.Namespace(name="render", command=["--", "blender"], mem=None))
        self.assertIn("It waits for the background slot and enough free memory.", out.getvalue())

    def test_hook_refuses_heavy_work_on_the_memory_reserve(self):
        self.set_available(2)
        (self.root / "config/config.json").write_text(json.dumps({key: v for key, v in RELAXED.items() if key != "mem"}))
        out = io.StringIO()
        call = json.dumps({"tool_name": "Bash", "tool_input": {"command": "npm test"}})
        with mock.patch.object(gate.sys, "stdin", io.StringIO(call)), mock.patch.object(gate, "busiest", return_value=[]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gate.hook(), 0)
        reason = json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("memory 2.0 GB available (a new heavy run reserves 4 GB, mem.admit_gb.heavy)", reason)
        self.assertIn("gate run --wait 'npm test'", reason)

    def test_run_goes_through_the_wrapper_with_enforcement_off(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "systemd-run").write_text(FAKE_SYSTEMD_RUN)
        (bindir / "systemd-run").chmod(0o755)
        log = self.root / "systemd-run.log"
        err = io.StringIO()
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "SYSTEMD_RUN_LOG": str(log)}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_gate(["sh", "-c", "exit 5"]), 5)
        called = log.read_text().splitlines()
        self.assertIn("inscope", called)
        self.assertIn("--slice=gate.slice", called)
        self.assertFalse(any("Memory" in arg for arg in called))
        self.assertNotIn("memory limit", err.getvalue())
        self.assertEqual(list((self.state / "scopes").glob("*")), [])

    def test_run_wraps_the_command_in_a_limited_scope_and_cleans_up(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "systemd-run").write_text(FAKE_SYSTEMD_RUN)
        (bindir / "systemd-run").chmod(0o755)
        log = self.root / "systemd-run.log"
        (self.root / "config/config.json").write_text(json.dumps({**RELAXED, "mem_enforce": True}))
        args = argparse.Namespace(command=["--", "sh", "-c", "exit 4"], pool="job", name="render",
                                  wait=False, max_wait=None, mem=None)
        saved = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "SYSTEMD_RUN_LOG": str(log)}
        try:
            err = io.StringIO()
            with mock.patch.dict(os.environ, env), mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(gate.run(args), 4)
            self.assertIn("gate: memory limit 8G applied.", err.getvalue())
        finally:
            for signum, handler in saved.items():
                signal.signal(signum, handler)
        called = log.read_text().splitlines()
        self.assertIn(f"MemoryMax={8 * GiB}", called)
        self.assertIn("--slice=gate-background.slice", called)
        self.assertIn("inscope", called)
        self.assertEqual(list((self.state / "scopes").glob("*")), [])
        self.assertEqual(list(self.state.glob("job-*.json")), [])

    def test_systemd_describes_a_scope_by_terminal_and_name_not_by_its_command(self):
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "systemd-run").write_text(FAKE_SYSTEMD_RUN)
        (bindir / "systemd-run").chmod(0o755)
        log = self.root / "systemd-run.log"
        env = {"PATH": f"{bindir}:{os.environ['PATH']}", "SYSTEMD_RUN_LOG": str(log), "HC_TERMINAL_ID": "t5r"}
        with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.run_gate(["sh", "-c", "exit 0", "deploy --token abc123"], name="app"), 0)
        called = log.read_text().splitlines()
        self.assertEqual([arg for arg in called if arg.startswith("--description")],
                         ["--description=gate run t5r app"] * 2)
        calls = self.fake_systemd()
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t5r"}), \
                mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()):
            gate.job(argparse.Namespace(name="render", command=["--", "blender", "--key", "k1"], mem=None))
        [service] = calls
        self.assertIn("--description=gate job t5r render", service[:service.index("--")])

    def test_redaction_is_linear_on_long_unbroken_arguments(self):
        """Patterns with nested or ambiguous quantifiers took 19 s on one 128 KB dotted argument."""
        shapes = {"dotted": "a." * 65536, "dashes": "-" * 131072, "colons": "a:" * 65536,
                  "secret words": "key" * 43690, "assignments": "a=" * 65536, "url": "https://" + "a:" * 65532,
                  "options": "-a " * 43690, "quotes": "'" * 131072, "spaces": "a" + " " * 131070 + "b",
                  "headers": "-H 'Cookie: " * 10922, "bearers": "Bearer " * 18724}
        for name, text in shapes.items():
            with self.subTest(name):
                for _ in range(3):
                    began = time.perf_counter()
                    gate.redact(text)
                    took = time.perf_counter() - began
                    if took < 0.2:
                        break
                self.assertLess(took, 0.2)

    def test_secret_values_are_hidden(self):
        keys = ("AKIAABCDEFGHIJKLMNOP sk-ant-api03-abcdefghijklmnop sk-abcdefghijklmnopqrst "
                "ghp_abcdefghijklmnop1234 gho_abcdefghijklmnop1234 ghs_abcdefghijklmnop1234 "
                "github_pat_11ABCDEFG0123456789 xoxb-1234-5678-abcdefgh xoxp-1234-5678-abcdefgh "
                "glpat-abcdefghij1234567890")
        cases = (
            ("deploy --token abc123 --verbose", "deploy --token *** --verbose"),
            ("deploy --token 'a b c' --verbose", "deploy --token '***' --verbose"),
            ("node --no-auth --port 80 -p 8080", "node --no-auth --port 80 -p 8080"),
            ("curl -H 'Authorization: Bearer eyJ1 x' https://example.com",
             "curl -H 'Authorization: ***' https://example.com"),
            ("curl --header 'X-Api-Key: k1' -H 'Accept: text/html'", "curl --header 'X-Api-Key: ***' -H 'Accept: text/html'"),
            ("curl -H Cookie:sid=1 -H 'X-Auth-Token: t 1' -H \"Proxy-Authorization: Basic b1\"",
             "curl -H Cookie:*** -H 'X-Auth-Token: ***' -H \"Proxy-Authorization: ***\""),
            ("curl --header=X-Session-Secret:s1 -H 'X-Request-Id: r1'", "curl --header=X-Session-Secret:*** -H 'X-Request-Id: r1'"),
            ("node app.js Bearer abc", "node app.js Bearer ***"),
            ("curl -u alice:pw1 https://x", "curl -u alice:*** https://x"),
            ("curl --user 'alice:p w' https://x", "curl --user 'alice:***' https://x"),
            ("mysql -uroot -pHunter2 db", "mysql -uroot -p*** db"),
            ("/usr/bin/mysqldump -p'my pw' db", "/usr/bin/mysqldump -p'***' db"),
            ("mariadb -ps1 db", "mariadb -p*** db"),
            ("mysql -p db", "mysql -p db"),
            ("node -p8080 x.js", "node -p8080 x.js"),
            ("sshpass -p pw1 ssh host", "sshpass -p *** ssh host"),
            ("sshpass -ppw1 ssh host", "sshpass -p*** ssh host"),
            ("docker login -u bob -p pw1 reg.io", "docker login -u bob -p *** reg.io"),
            ("docker login --password pw1 reg.io", "docker login --password *** reg.io"),
            ("docker run -p 8080:80 img", "docker run -p 8080:80 img"),
            ("tool --pass p1 --pwd p2 --pat p3 --path /x", "tool --pass *** --pwd *** --pat *** --path /x"),
            ("openssl rsa -passin pass:pw1 -in f", "openssl rsa -passin pass:*** -in f"),
            ("git clone https://ghp_abc123@github.com/o/r", "git clone https://***@github.com/o/r"),
            ("curl https://bob:pw1@example.com/x", "curl https://bob:***@example.com/x"),
            ("curl 'https://s3.example.com/o?X-Amz-Credential=AK%2F1&X-Amz-Signature=ab12&x=1'",
             "curl 'https://s3.example.com/o?X-Amz-Credential=***&X-Amz-Signature=***&x=1'"),
            ("open 'https://x/cb?code=c1&state=s&sig=g1&access_token=a1&token=t1&key=k1#f'",
             "open 'https://x/cb?code=***&state=s&sig=***&access_token=***&token=***&key=***#f'"),
            ("python -c '{\"password\": \"a b\", \"user\": \"u\"}'", "python -c '{\"password\": \"***\", \"user\": \"u\"}'"),
            ("python -c \"api_key = 'k 1'\"", "python -c \"api_key = '***'\""),
            ("GITHUB_TOKEN=t1 AWS_SECRET_ACCESS_KEY='a b' npm publish", "GITHUB_TOKEN=*** AWS_SECRET_ACCESS_KEY='***' npm publish"),
            ("tool --api-key=k1 --client-secret s1 --auth-file /a", "tool --api-key=*** --client-secret *** --auth-file ***"),
            (f"echo {keys}", "echo AKIA*** sk-ant-*** sk-*** ghp_*** gho_*** ghs_*** github_pat_*** xoxb-*** xoxp-*** glpat-***"),
            ("pip install scikit-learn sk-learn; npm run task-runner", "pip install scikit-learn sk-learn; npm run task-runner"))
        for command, shown in cases:
            with self.subTest(command):
                self.assertEqual(gate.redact(command), shown)
                self.assertEqual(gate.redact(shown), shown)

    def test_the_runs_own_command_is_stored_and_shown_with_secrets_hidden(self):
        record = {**gate.lease_record("heavy", "app", "deploy --token abc123"), "terminal": "t5r"}
        self.assertEqual(record["command"], "deploy --token ***")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            gate.finish_run(record, "deploy --token abc123", self.sidecar(peak_bytes=GiB, oom_kill=1), 137,
                            time.time(), None)
        self.assertIn("deploy --token ***", err.getvalue())
        older = {**self.log_entries()[0], "command": "x --token abc123"}
        with (self.state / "memory.jsonl").open("a") as stream:
            stream.write(json.dumps(older) + "\n")
        gate.write_json(self.state / "heavy-1.json", {**record, "slot": 1, "command": "x --token abc123"})
        shown = [err.getvalue(), (self.state / "memory.jsonl").read_text().splitlines()[0]]
        for action, options in ((gate.status, {"json": False}), (gate.status, {"json": True}),
                                (gate.mem_report, {"top": 30})):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                action(argparse.Namespace(**options))
            shown.append(out.getvalue())
        self.assertIn("x --token ***", shown[2])
        self.assertIn("x --token ***", shown[4])
        self.assertEqual([text for text in shown if "abc123" in text], [])

    def test_the_run_log_is_readable_only_by_its_owner(self):
        log = self.state / "memory.jsonl"
        gate.log_peak({"command": "npm test"})
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        log.chmod(0o644)
        gate.log_peak({"command": "npm test"})
        self.assertEqual((stat.S_IMODE(log.stat().st_mode), len(self.log_entries())), (0o600, 2))

    def test_new_state_directories_are_private(self):
        gate.write_json(self.state / "scopes" / "1.json", {})
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (self.state, self.state / "scopes")],
                         [0o700, 0o700])


if __name__ == "__main__":
    unittest.main()

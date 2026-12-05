import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"
SPEC = importlib.util.spec_from_file_location("resource_gate", GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)

RELAXED = {"cpu_pressure_pct": 101, "load_per_cpu": 10_000, "min_mem_available_pct": 0, "max_disk_used_pct": 101}
OVERLOADED = {**RELAXED, "cpu_pressure_pct": -1, "load_per_cpu": -1}
# A waiter looks again every 0.2 s here, not every 5 s, and loses its place after 3 s without looking.
FAST_WAITS = {"wait_poll_s": 0.2, "stale_wait_s": 3}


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


class RedactTest(unittest.TestCase):
    # Invented secrets only.
    CASES = {
        "FOO_SECRET=hunter2-invented npm test": "FOO_SECRET=[redacted] npm test",
        "export gh_token='a b c' && make": "export gh_token=[redacted] && make",
        'DB_PASSWORD="x\\"y" API_KEY=zz9 SESSION_COOKIE=c1 AUTH_HEADER=h1 MY_CREDENTIALS=c2 DB_PASSWD=p2 pytest':
            "DB_PASSWORD=[redacted] API_KEY=[redacted] SESSION_COOKIE=[redacted] AUTH_HEADER=[redacted] "
            "MY_CREDENTIALS=[redacted] DB_PASSWD=[redacted] pytest",
        "cli --token abc --password=qq --api-key k1 --secret s1 --client-secret s2 --token --verbose":
            "cli --token [redacted] --password=[redacted] --api-key [redacted] --secret [redacted] "
            "--client-secret [redacted] --token --verbose",
        "mysql -u root -pInventedPw db": "mysql -u root -p[redacted] db",
        "mysqldump -h db -pInventedPw x > out.sql": "mysqldump -h db -p[redacted] x > out.sql",
        "git clone https://bob:inv3nted@example.com/x/y.git": "git clone https://bob:[redacted]@example.com/x/y.git",
        "curl -H 'Authorization: Bearer abc.def' 'https://x.example/?token=abc&q=1'":
            "curl -H 'Authorization: Bearer [redacted]' 'https://x.example/?token=[redacted]&q=1'",
        'curl -H "Authorization: Basic dXNlcjpw" -H "X-Api-Key: k123" u':
            'curl -H "Authorization: Basic [redacted]" -H "X-Api-Key: [redacted]" u',
        "echo Bearer tok123": "echo Bearer [redacted]",
        "use ghp_" + "A" * 36 + " github_pat_" + "1" * 30 + " sk-ant-" + "b" * 24 + " xoxb-1234-" + "c" * 12
        + " AKIA" + "D" * 16: "use [redacted] [redacted] [redacted] [redacted] [redacted]",
        # (a) the whole shell word: $'...', quotes glued to more text
        "MY_SECRET=$'a b inv3nted' make": "MY_SECRET=[redacted] make",
        "MY_SECRET=ab'c d'inv3nted make": "MY_SECRET=[redacted] make",
        "bash -c 'X_TOKEN=\"a b\" make'": "bash -c 'X_TOKEN=[redacted] make'",
        'bash -c "X_TOKEN=\\"a b\\" make"': 'bash -c "X_TOKEN=[redacted] make"',
        # (b) a quote left open, as in a command cut at 200 characters, runs to the end
        'npm test && MY_SECRET="abc inv3nted': "npm test && MY_SECRET=[redacted]",
        "cli --token 'abc inv3nted": "cli --token [redacted]",
        # (c) curl -u, sshpass, openssl, one-dash flags, underscore flags, --auth
        "curl -u bob:inv3nted https://h": "curl -u bob:[redacted] https://h",
        "curl --user 'bob:in v3nted' h": "curl --user 'bob:[redacted]' h",
        "sshpass -p inv3nted ssh h && sshpass -pinv3nted ssh h":
            "sshpass -p [redacted] ssh h && sshpass -p[redacted] ssh h",
        "openssl enc -pass pass:inv3nted -passin pass:x2": "openssl enc -pass [redacted] -passin [redacted]",
        "tool -p inv3nted -password inv3nted --api_key k1 --api_key=k2 --auth a1":
            "tool -p [redacted] -password [redacted] --api_key [redacted] --api_key=[redacted] --auth [redacted]",
        # (d) JSON secret keys, quoted, bare, and escaped inside a double-quoted argument
        """curl -d '{"password":"inv3nted","api_key": "k1","apikey":k2,"auth":true,"name":"x"}' h""":
            """curl -d '{"password":"[redacted]","api_key": "[redacted]","apikey":[redacted],"auth":[redacted],"""
            """"name":"x"}' h""",
        'curl -d "{\\"secret\\": \\"inv3nted\\"}" h': 'curl -d "{\\"secret\\": \\"[redacted]\\"}" h',
        # (e) a URL password holding @ or /, and a token as the whole userinfo
        "curl https://bob:ab@inv3nted@h/ https://bob:a/inv3nted@h/":
            "curl https://bob:[redacted]@h/ https://bob:[redacted]@h/",
        "git clone https://Inv3ntedT0ken@github.com/x/y": "git clone https://[redacted]@github.com/x/y",
        # (f) names without the secret words
        "PGPASS=x1 SESSIONID=x2 DB_PASS=x3 curl 'https://h/x?sig=x4&X-Amz-Signature=x5' -b connect.sid=x6":
            "PGPASS=[redacted] SESSIONID=[redacted] DB_PASS=[redacted] curl "
            "'https://h/x?sig=[redacted]&X-Amz-Signature=[redacted]' -b connect.sid=[redacted]",
        # key: a name ending in KEY, or holding API_KEY, ACCESS_KEY, PRIVATE_KEY or SECRET_KEY
        "KEY=k1 SSH_KEY=k2 tls-key=k3 OPENAI_APIKEY=k4 AWS_ACCESS_KEY_ID=k5 PRIVATE_KEY_PEM=k6 SECRET_KEY_BASE=k7 x":
            "KEY=[redacted] SSH_KEY=[redacted] tls-key=[redacted] OPENAI_APIKEY=[redacted] AWS_ACCESS_KEY_ID=[redacted] "
            "PRIVATE_KEY_PEM=[redacted] SECRET_KEY_BASE=[redacted] x",
        # (g) more token shapes, and tokens glued after letters or digits
        "echo ASIA" + "G" * 16 + " glpat-" + "h" * 20 + " eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln X=abcghp_" + "B" * 36
        + " foosk-" + "c" * 30: "echo [redacted] [redacted] [redacted] X=abc[redacted] foo[redacted]",
    }
    UNCHANGED = ["mysql -u root -p db", "cp -pr a b", "mkdir -p x", "npx jest src/keyboard.test.ts",
                 "pytest -k test_auth", "gate run --remote auto --wait 'npm test'", "cd ~/desk-something-long-name",
                 "git push origin HEAD:refs/heads/x", "python3 -m unittest tests.test_resource_gate", "",
                 "ssh -p 2222 h", "docker run -p 8080:80 -u 1000:1000 img", "git clone https://git@example.com/x",
                 "curl http://localhost:8080/@scope/pkg", "mysql -u root -p db", "bash -c 'mkdir -p out'",
                 "git add -p", "pytest -p no:cacheprovider", "echo design=a assign=b passthrough=c",
                 "KEYBOARD=us MONKEY=1 CACHE_KEY_PREFIX=v1 keymap=dvorak make --sort-keys=name"]

    def test_secret_values_are_redacted_and_the_rest_kept(self):
        for command, redacted in self.CASES.items():
            with self.subTest(command=command):
                self.assertEqual(gate.redact(command), redacted)
                self.assertEqual(gate.redact(redacted), redacted)

    def test_commands_without_secrets_are_unchanged(self):
        for command in [*self.UNCHANGED, *ClassifyTest.CASES]:
            with self.subTest(command=command):
                self.assertEqual(gate.redact(command), command)

    def test_runs_that_differ_only_in_a_secret_record_the_same_command(self):
        for template in ("FOO_SECRET={} npm test", "cli --token {} build", "mysql -p{} db",
                         "git fetch https://u:{}@example.com/r", "curl -H 'Authorization: Bearer {}' x"):
            with self.subTest(template=template):
                one, two = (gate.lease_record("heavy", "n", template.format(value))
                            for value in ("invented-one", "invented-two"))
                self.assertEqual(one["command"], two["command"])
                self.assertNotIn("invented", one["command"])

    def test_a_secret_past_the_cut_is_redacted_before_the_command_is_cut(self):
        command = "x" * 190 + " ghp_" + "Z" * 36
        self.assertNotIn("ghp_", gate.lease_record("heavy", "n", command)["command"])
        self.assertEqual(len(gate.lease_record("heavy", "n", command)["command"]), 200)

    def test_the_memory_cleanup_script_rewrites_only_lines_with_secrets(self):
        script = Path(__file__).resolve().parents[1] / "scripts/redact-gate-memory.py"
        lines = [{"cwd": "/w", "command": "FOO_SECRET=invented-one npm test", "peak_mb": 10},
                 {"cwd": "/w", "command": "FOO_SECRET=invented-two npm test", "peak_mb": 12},
                 {"cwd": "/w", "command": "npm test", "peak_mb": 11}]
        text = "".join(json.dumps(line) + "\n" for line in lines) + "not json --token invented-three\n"
        for backup in (False, True):
            with self.subTest(backup=backup), tempfile.TemporaryDirectory() as directory:
                memory = Path(directory) / "memory.jsonl"
                memory.write_text(text)
                memory.chmod(0o644)
                done = subprocess.run([sys.executable, str(script), str(memory), *(["--backup"] if backup else [])],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, "3\n", ""))
                self.assertNotIn("invented", memory.read_text())
                self.assertEqual(memory.stat().st_mode & 0o777, 0o600)
                rows = memory.read_text().splitlines()
                self.assertEqual(json.loads(rows[0]), {**lines[0], "command": "FOO_SECRET=[redacted] npm test"})
                self.assertEqual(json.loads(rows[0])["command"], json.loads(rows[1])["command"])
                self.assertEqual(rows[2:], [json.dumps(lines[2]), "not json --token [redacted]"])
                kept = sorted(Path(directory).glob("memory.jsonl.bak-*"))
                self.assertEqual(len(kept), int(backup))
                for path in kept:
                    self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), (text, 0o600))
                again = subprocess.run([sys.executable, str(script), str(memory)], capture_output=True, text=True)
                self.assertEqual(again.stdout, "0\n")


class WaitSettingsTest(unittest.TestCase):
    """wait_poll_s and stale_wait_s: positive numbers, the poll below the stale limit; else the defaults."""

    def settings_from(self, values):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "config.json").write_text(json.dumps(values))
            with unittest.mock.patch.object(gate, "CONFIG", Path(root)), \
                    unittest.mock.patch("sys.stderr", new_callable=__import__("io").StringIO) as err:
                cfg = gate.settings()
        return (cfg["wait_poll_s"], cfg["stale_wait_s"]), err.getvalue()

    def test_good_values_are_kept_quietly(self):
        self.assertEqual(self.settings_from({"wait_poll_s": 0.2, "stale_wait_s": 3}), ((0.2, 3), ""))

    def test_bad_values_fall_back_to_the_defaults_with_a_warning(self):
        defaults = (gate.DEFAULTS["wait_poll_s"], gate.DEFAULTS["stale_wait_s"])
        for values in ({"wait_poll_s": 0}, {"stale_wait_s": -1}, {"wait_poll_s": "5"}, {"wait_poll_s": True},
                       {"wait_poll_s": 60, "stale_wait_s": 30}, {"wait_poll_s": 10, "stale_wait_s": 10},
                       {"stale_wait_s": float("nan")}, {"wait_poll_s": None}):
            with self.subTest(values=values):
                got, warning = self.settings_from(values)
                self.assertEqual(got, defaults)
                self.assertIn("gate: wait_poll_s", warning)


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
        (self.config / "config.json").write_text(json.dumps({**FAST_WAITS, **values, **extra}))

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

    def capacity_launch(self):
        # No arbitrary executable can be passed to launch-spawn. Stand in for the
        # installed Herdr client, which announces that a launch is in flight.
        home = Path(self.directory.name) / "home"
        hc = home / ".local/bin/hc"
        hc.parent.mkdir(parents=True)
        hc.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\ncase "$*" in *hold-start*) read -r x;; esac\n')
        hc.chmod(0o755)
        self.env["HOME"] = str(home)
        return ("launch-spawn", "--name", "child", "--cwd", str(home), "--", "claude")

    def test_a_lease_records_the_command_with_its_secrets_redacted(self):
        commands = []
        for value in ("invented-one", "invented-two"):
            lease = 'cat "$XDG_STATE_HOME/resource-gate/heavy-1.json"'
            shown = self.gate("run", "--", f"FOO_SECRET={value} sh -c '{lease}'")
            self.assertEqual(shown.returncode, 0, shown.stderr)
            self.assertNotIn("invented", shown.stdout)
            commands.append(json.loads(shown.stdout)["command"])
        self.assertEqual(commands[0], commands[1])
        self.assertTrue(commands[0].startswith("FOO_SECRET=[redacted] sh -c "), commands[0])

    def test_capacity_launch_ignores_heavy_slots_but_refuses_host_pressure(self):
        launch = self.capacity_launch()
        holder = self.hold_slot()
        try:
            allowed = self.gate(*launch, "Do work")
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            self.assertEqual(allowed.stdout.splitlines(),
                             ["run", "--bg", "--json", "--name", "child", "--cwd", self.env["HOME"],
                              "--label", "spawned-by=t9z", "--no-parent", "claude", "Do work"])
            for limits, reason in (({"min_mem_available_pct": 101}, "memory"),
                                   ({"max_disk_used_pct": -1}, "disk"), (OVERLOADED, "spawn")):
                self.limits({**RELAXED, **limits})
                refused = self.gate(*launch, "Do work")
                self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
                self.assertIn(reason, refused.stderr)
            self.assertIn("holder", self.gate("status").stdout)
        finally:
            holder.terminate()
            holder.communicate(timeout=10)

    def test_capacity_launch_refuses_concurrent_launch_then_releases_lock(self):
        launch = self.capacity_launch()
        with subprocess.Popen([sys.executable, str(GATE), *launch, "hold-start"], env=self.env,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as starting:
            try:
                self.assertEqual(starting.stdout.readline(), "run\n")
                refused = self.gate(*launch, "Do other work")
                self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
                self.assertIn("another terminal is starting", refused.stderr)
            finally:
                starting.stdin.close()
                starting.wait(timeout=10)
        allowed = self.gate(*launch, "Retry")
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_capacity_launch_rejects_other_commands_and_fails_when_off(self):
        launch = self.capacity_launch()
        for invalid in ((*launch[:-1], "sh", "Run this"), (*launch, "--on=mmc-bot")):
            refused = self.gate(*invalid)
            self.assertNotEqual(refused.returncode, 0)
            self.assertEqual(refused.stdout, "")
        self.assertEqual(self.gate("off", "test").returncode, 0)
        refused = self.gate(*launch, "Do work")
        self.assertEqual((refused.returncode, refused.stdout), (gate.REFUSED, ""))
        self.assertIn("resource admission is off", refused.stderr)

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

    def read_until(self, process, text):
        """The waiter's stderr up to and including the line that has `text`; the waiter is killed after 60 s."""
        guard = threading.Timer(60, process.kill)
        guard.start()
        seen = ""
        try:
            while text not in seen:
                line = process.stderr.readline()
                self.assertTrue(line, f"{text!r} never came; stderr: {seen}")
                seen += line
        finally:
            guard.cancel()
        return seen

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
        # The waiter must still be queued after the holder ends: it does not look again during this test.
        self.limits(RELAXED, heavy_slots=1, wait_poll_s=60, stale_wait_s=120)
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
        holder = self.hold_slot()
        older = self.waiter("older", log)
        self.await_status("older")
        newer = self.waiter("newer", log)
        self.await_status("newer")
        # Hold both waiters still while the slot frees, so they are still queued when the plain run asks.
        for process in (older, newer):
            os.kill(process.pid, signal.SIGSTOP)
        holder.terminate()
        holder.wait()
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)
        for process in (older, newer):
            os.kill(process.pid, signal.SIGCONT)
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
            newer.communicate(timeout=FAST_WAITS["stale_wait_s"] + 30)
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
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "60"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        older = self.waiter("older", log, env, installed)
        self.await_status("older")
        newer = self.waiter("newer", log, env, installed)
        self.await_status("newer")
        installed.write_text(GATE.read_text() + "\n# updated\n")
        seen = {process: self.read_until(process, "updated while waiting") for process in (older, newer)}
        holder.terminate()  # only now: each waiter has moved to the new version
        for process in (older, newer):
            _, err = process.communicate(timeout=60)
            self.assertEqual(process.returncode, 0, seen[process] + err)
            self.assertIn("updated while waiting", seen[process] + err)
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
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--name", "holder", "--", "sleep", "60"],
                                  env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        waiter = subprocess.Popen([sys.executable, str(installed), "run", "--wait", "--", "echo", "ran"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.await_status("wait:heavy")
        installed.write_text(GATE.read_text() + "\n# updated\n")
        seen = self.read_until(waiter, "updated while waiting")
        holder.terminate()  # only now: the waiter has moved to the new version
        out, err = waiter.communicate(timeout=60)
        err = seen + err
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

    def test_kill_switch_passes_everything(self):
        self.limits(OVERLOADED)
        self.gate("off", "testing")
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        self.gate("on")
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)


class CodexTrustTest(unittest.TestCase):
    """`gate install` records Codex's approval of the gate's own hook, so a new Codex home runs the gate at once."""

    OTHER = {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": "/h/other-tool-hook", "timeout": 10}]}
    OTHER_TRUST = '[hooks.state."/elsewhere/hooks.json:pre_tool_use:0:0"]\ntrusted_hash = "sha256:other"\n'

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.home = Path(self.directory.name).resolve() / "home"
        self.codex = self.home / ".codex"
        self.codex.mkdir(parents=True)
        self.account = self.home / ".config/ai-accounts/accounts/work/codex"
        self.account.mkdir(parents=True)
        (self.home / ".config/ai-accounts/profiles").mkdir()
        (self.home / ".config/ai-accounts/profiles/work.json").write_text(json.dumps({"codex": str(self.account)}))
        self.empty_path = Path(self.directory.name) / "bin"  # no systemctl: a Linux run writes no real slices
        self.empty_path.mkdir()
        self.handler = {"type": "command", "command": str(self.home / ".local/share/herdr-tools/resource-gate-hook"),
                        "timeout": 30}
        self.digest = gate.codex_hook_hash("pre_tool_use", "Bash", self.handler)

    def tearDown(self):
        self.directory.cleanup()

    def gate(self, action):
        result = subprocess.run([sys.executable, str(GATE), action], capture_output=True, text=True, timeout=60,
                                env={**os.environ, "HOME": str(self.home), "PATH": str(self.empty_path)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def record(self, home, index, digest=None):
        return (f'[hooks.state."{home}/hooks.json:pre_tool_use:{index}:0"]\n'
                f'trusted_hash = "{digest or self.digest}"\n')

    def snapshot(self):
        return {str(path): path.read_bytes() for path in self.home.rglob("*") if path.is_file()}

    def test_codex_trust_hash_matches_a_record_codex_wrote(self):
        # From mmc-bot's ~/.codex/config.toml, written by Codex's own /hooks review of the gate's hook.
        handler = {"type": "command", "command": "/home/ubuntu/.local/share/herdr-tools/resource-gate-hook",
                   "timeout": 30}
        self.assertEqual(gate.codex_hook_hash("pre_tool_use", "Bash", handler),
                         "sha256:c881ba9910c657a252b498c8c42accb8af1cbf6b2b2f5c89a07ea990d99eaf7c")

    def test_install_trusts_the_gate_hook_in_every_codex_home_and_a_reinstall_changes_nothing(self):
        config = 'model = "m"\n\n' + self.OTHER_TRUST
        (self.codex / "config.toml").write_text(config)
        changed = self.gate("install")["changed"]
        self.assertIn(str(self.codex / "config.toml"), changed)
        self.assertIn(str(self.account / "config.toml"), changed)
        self.assertEqual((self.codex / "config.toml").read_text(), config + "\n" + self.record(self.codex, 0))
        self.assertEqual((self.account / "config.toml").read_text(), self.record(self.account, 0))
        self.assertEqual(Path(str(self.codex / "config.toml") + ".before-resource-gate").read_text(), config)
        self.assertFalse(Path(str(self.account / "config.toml") + ".before-resource-gate").exists())
        before = self.snapshot()
        self.assertEqual(self.gate("install")["changed"], [])
        self.assertEqual(self.snapshot(), before)

    def test_another_tools_hooks_and_trust_records_are_untouched(self):
        gate_entry = {"matcher": "Bash", "hooks": [self.handler]}
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [gate_entry, self.OTHER]}}))
        others = (self.OTHER_TRUST + "\n" + self.record(self.codex, 1, "sha256:other-tool")
                  + '\n[hooks.state."plugin@market:hooks/hooks.json:pre_tool_use:0:0"]\n'
                  + f'trusted_hash = "{self.digest}"\nenabled = true\n')
        (self.codex / "config.toml").write_text(others)
        self.gate("install")
        groups = json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups, [gate_entry, self.OTHER])  # still in place, so the other tool's key still fits
        self.assertEqual((self.codex / "config.toml").read_text(), others + "\n" + self.record(self.codex, 0))

    def test_a_changed_hook_command_gets_a_fresh_record(self):
        old = {"type": "command", "command": "/old/home/.local/share/herdr-tools/resource-gate-hook", "timeout": 30}
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [old]}, self.OTHER]}}))
        old_digest = gate.codex_hook_hash("pre_tool_use", "Bash", old)
        (self.codex / "config.toml").write_text(self.record(self.codex, 0, old_digest).rstrip("\n")
                                                + "\nenabled = true\n\n" + self.OTHER_TRUST)
        self.gate("install")
        groups = json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"]
        self.assertEqual(groups, [{"matcher": "Bash", "hooks": [self.handler]}, self.OTHER])
        self.assertEqual((self.codex / "config.toml").read_text(),
                         self.record(self.codex, 0) + "enabled = true\n\n" + self.OTHER_TRUST)

    def test_a_record_the_owner_turned_off_stays_off(self):
        disabled = self.record(self.codex, 0, "sha256:old") + "enabled = false\n"
        (self.codex / "config.toml").write_text(disabled)
        self.gate("install")
        self.assertEqual((self.codex / "config.toml").read_text(), disabled)

    def test_a_record_left_at_an_old_position_moves_with_the_gate_entry(self):
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [self.OTHER]}}))
        (self.codex / "config.toml").write_text(self.OTHER_TRUST + "\n" + self.record(self.codex, 0))
        self.gate("install")
        self.assertEqual((self.codex / "config.toml").read_text(), self.OTHER_TRUST + "\n" + self.record(self.codex, 1))

    def test_uninstall_removes_exactly_what_install_added(self):
        (self.codex / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": [self.OTHER]}}))
        config = 'model = "m"\n\n' + self.OTHER_TRUST
        (self.codex / "config.toml").write_text(config)
        self.gate("install")
        self.assertIn(str(self.codex / "config.toml"), self.gate("uninstall")["removed_hooks_from"])
        self.assertEqual((self.codex / "config.toml").read_text(), config)
        self.assertFalse((self.account / "config.toml").exists())  # install created it, so it goes
        self.assertEqual(json.loads((self.codex / "hooks.json").read_text())["hooks"]["PreToolUse"], [self.OTHER])
        self.assertEqual(self.gate("uninstall")["removed_hooks_from"], [])


FAKE_HC = r'''#!/usr/bin/env python3
"""hc for tests: `machine ls` from $FAKE_HC_MACHINES; `exec --on M` runs locally with HOME=$FAKE_HC_ROOT/m/M."""
import json, os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["machine", "ls"]:
    names = [m for m in os.environ.get("FAKE_HC_MACHINES", "").split(",") if m]
    print(json.dumps({"machines": [{"name": m, "state": "connected"} for m in names]}))
    sys.exit(0)
args, on, piped = args[1:], None, False
while args and args[0] != "--":
    arg = args.pop(0)
    if arg == "--on":
        on = args.pop(0)
    elif arg in ("--timeout", "--cwd", "--env"):
        args.pop(0)
    elif arg == "-i":
        piped = True
if on in os.environ.get("FAKE_HC_DOWN", "").split(","):
    sys.exit("hc: machine is not connected")
home = os.path.join(os.environ["FAKE_HC_ROOT"], "m", on)
env = {**os.environ, "HOME": home}
with open(os.path.join(os.environ["FAKE_HC_ROOT"], "calls.jsonl"), "a") as trace:
    trace.write(json.dumps({"argv": args[1:], "stdin": piped}) + "\n")
sys.exit(subprocess.run(args[1:], cwd=home, env=env, stdin=None if piped else subprocess.DEVNULL).returncode)
'''

REMOTE_TEST_RUNNER = r"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

source = sys.argv.pop(1)
spec = importlib.util.spec_from_file_location("test_gate", source)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
config = json.loads((Path.home() / ".config/resource-gate/config.json").read_text())
gate.HEARTBEAT_S = float(config.get("test_heartbeat_s", 60))
gate.REMOTE_LOG_BYTES = int(config.get("test_log_bytes", gate.REMOTE_LOG_BYTES))

def sandbox(work, limits=None):
    gate.REMOTE_JOB_ROOT = work
    (work / "tree").rename(work / "input")
    env = {"PATH": gate.REMOTE_PATH, "HOME": str(work / "home"), "TMPDIR": "/tmp", "LANG": "C.UTF-8"}
    return ["env", "-i", *(f"{key}={value}" for key, value in env.items()),
            "sh", "-c", 'cd "$1" && shift && exec "$@"', "sh", str(work)]

launch_systemd = gate.launch_remote_unit
def launch(unit, runner):
    if config.get("test_real_systemd"):
        return launch_systemd(unit, runner)
    subprocess.Popen(runner, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    print(json.dumps({"launch": "test"}))
    return 0

def problem():
    if gate.OFF.exists():
        return "destination resource gate is off"
    return ""

gate.sandbox_argv = sandbox
gate.launch_remote_unit = launch
gate.remote_support_problem = problem
if not config.get("test_real_systemd"):
    gate.require_remote_unit = lambda _run_id: None
sys.exit(gate.main())
"""


USER_SYSTEMD = gate.LINUX and bool(shutil.which("systemd-run")) and subprocess.run(
    ["systemctl", "--user", "show-environment"], capture_output=True).returncode == 0


class RemoteRunTest(unittest.TestCase):
    """`gate run --remote` against machines faked by an hc that runs `exec --on M` here, with M's own HOME."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp()).resolve()  # macOS: /var is /private/var
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.root)])
        self.local = self.home(self.root / "local", heavy_slots=1)
        hc = self.local / ".local/bin/hc"
        hc.write_text(FAKE_HC)
        hc.chmod(0o755)
        (self.local / ".config/desk").mkdir(parents=True)
        (self.local / ".config/desk/machine").write_text("caller-box\n")  # the desk machine name beats the hostname
        self.bots = {"bot-a": self.home(self.root / "m/bot-a", heavy_slots=1),
                     "bot-b": self.home(self.root / "m/bot-b", heavy_slots=3)}
        self.repo = self.root / "work/telegram-control"
        self.repo.mkdir(parents=True)
        git = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True)
        git("init", "-q")
        git("remote", "add", "origin", "https://github.com/someone/telegram-control.git")
        (self.repo / ".gitignore").write_text("*.log\n")
        (self.repo / "committed.txt").write_text("old\n")
        (self.repo / "gone.txt").write_text("gone\n")
        inner = self.repo / "vendor/lib"  # a submodule's checkout: a gitlink in the outer repo
        inner.mkdir(parents=True)
        (inner / "inner.txt").write_text("inner\n")
        subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(inner), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "i"], check=True)
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        (self.repo / "committed.txt").write_text("changed\n")
        (self.repo / "gone.txt").unlink()
        (self.repo / "new.txt").write_text("new\n")
        (self.repo / "ignored.log").write_text("ignored\n")
        self.env = {key: value for key, value in os.environ.items()
                    if key not in ("XDG_STATE_HOME", "XDG_CONFIG_HOME", gate.NESTED)}
        self.env.update(HOME=str(self.local), FAKE_HC_ROOT=str(self.root), FAKE_HC_MACHINES="bot-a,bot-b",
                        SECRET_TOKEN="leaked-secret")

    def home(self, path: Path, heavy_slots: int) -> Path:
        (path / ".local/bin").mkdir(parents=True)
        (path / ".config/resource-gate").mkdir(parents=True)
        (path / ".config/resource-gate/config.json").write_text(json.dumps({**RELAXED, "heavy_slots": heavy_slots}))
        wrapper = path / ".local/bin/gate"
        shim = path / "test_runner.py"
        shim.write_text(REMOTE_TEST_RUNNER)
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{shim}" "{GATE}" "$@"\n')
        wrapper.chmod(0o755)
        return path

    def gate(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(GATE), "run", *args], cwd=self.repo, env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def leftovers(self, bot: str) -> list[str]:
        return sorted(path.name for path in (self.bots[bot] / ".cache/gate-remote-v2").glob("*")
                      if gate.RUN_ID.fullmatch(path.name))

    def test_auto_ships_the_working_tree_to_the_freest_machine_and_returns_its_exit_code(self):
        stale = self.bots["bot-b"] / ".cache/gate-remote-v2/20200101T000000-deadbeef"
        (stale / "work").mkdir(parents=True)
        os.utime(stale, (0, 0))
        state = self.bots["bot-b"] / ".local/state/resource-gate/heavy-1.json"
        done = self.gate("--remote", "auto", f"cat vendor/lib/inner.txt committed.txt new.txt; ls; git status --short | wc -l | tr -d ' '; cat {state}; exit 3")
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertIn("running on bot-b: 3 free heavy slot(s) of 3", done.stderr)
        self.assertIn("inner\nchanged\nnew\n", done.stdout)
        listed = done.stdout.split("new\n", 1)[1]
        self.assertNotIn("ignored.log", listed)
        self.assertNotIn("gone.txt", listed)
        self.assertIn("\n0\n", listed)  # a clean one-commit git repo of the shipped tree
        lease = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual((lease["source"], lease["name"]), (f"caller-box:{self.repo}", "telegram-control@caller-box"))
        self.assertEqual(self.leftovers("bot-b"), [])  # its own run dir and the stale one
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_uses_the_installed_runner_and_sends_only_request_data(self):
        result = self.gate("--remote", "bot-a", "echo from-installed-runner")
        self.assertEqual((result.returncode, result.stdout), (0, "from-installed-runner\n"), result.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(all(call["argv"][:4] == [
            "sh", "-c", 'exec "$HOME/.local/bin/gate" remote-v2 "$@"', "sh"] for call in calls))
        self.assertEqual([call["argv"][4] for call in calls if call["stdin"]], ["upload", "start"])

    def test_incompatible_runner_refuses_before_staging(self):
        (self.bots["bot-a"] / ".local/bin/gate").write_text("#!/bin/sh\necho 'unsupported protocol' >&2\nexit 2\n")
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("unsupported protocol", done.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["argv"][4] for call in calls], ["probe"])
        self.assertEqual(self.leftovers("bot-a"), [])
        done = self.gate("--remote", "auto", "echo should-not-run", FAKE_HC_MACHINES="bot-a")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("unsupported protocol", done.stderr)

    def test_destination_without_write_limits_is_refused_before_staging(self):
        lost = self.bots["bot-a"] / ".local/bin/gate"
        probe = {"protocol": 2, "host": "bot-a", "cpus": 2, "heavy_slots": 1, "free": 1, "sandbox": True}
        lost.write_text("#!/bin/sh\necho '" + json.dumps(probe) + "'\n")
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("does not enforce workspace and log limits", done.stderr)
        calls = [json.loads(row) for row in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual([call["argv"][4] for call in calls], ["probe"])
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_disabled_destination_gate_refuses_before_staging(self):
        (self.bots["bot-a"] / ".config/resource-gate/off").touch()
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("destination resource gate is off", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_destination_rejects_a_worktree_larger_than_its_archive_limit(self):
        # Make only the fake installed destination stricter than the caller.
        shim = self.bots["bot-a"] / "test_runner.py"
        shim.write_text(shim.read_text().replace("gate.HEARTBEAT_S =", "gate.REMOTE_EXPANDED_BYTES = 1\ngate.HEARTBEAT_S ="))
        done = self.gate("--remote", "bot-a", "echo should-not-run")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("expanded worktree is too large", done.stdout)
        self.assertNotIn("should-not-run", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_remote_order_takes_the_first_machine_with_a_free_slot_then_the_local_gate(self):
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["bot-a", "bot-b"]}))
        done = self.gate("--remote", "auto", "true")
        self.assertIn("running on bot-a:", done.stderr)  # bot-b has more free slots, bot-a comes first
        state = self.bots["bot-a"] / ".local/state/resource-gate"
        held = subprocess.Popen([sys.executable, str(GATE), "run", "sleep 30"], cwd=self.bots["bot-a"],
                                env={**self.env, "HOME": str(self.bots["bot-a"])})
        self.addCleanup(held.wait)
        self.addCleanup(held.kill)
        deadline = time.time() + 10
        while not (state / "heavy-1.json").exists() and time.time() < deadline:
            time.sleep(0.1)
        done = self.gate("--remote", "auto", "true")
        self.assertIn("running on bot-b:", done.stderr)  # bot-a's only slot is held
        down = self.gate("--remote", "auto", "echo local", FAKE_HC_DOWN="bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("no free heavy slot on bot-a, bot-b", down.stderr)

    def test_the_command_sees_a_clean_environment(self):
        done = self.gate("--remote", "bot-a", "--", "env")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("leaked-secret", done.stdout)
        found = dict(line.split("=", 1) for line in done.stdout.splitlines())
        self.assertLessEqual(set(found), {"PATH", "HOME", "TMPDIR", "LANG", "PWD", "OLDPWD", "SHLVL", "_"})
        self.assertEqual(found["PATH"], gate.REMOTE_PATH)
        self.assertTrue(found["HOME"].startswith(str(self.bots["bot-a"] / ".cache/gate-remote-v2/")))

    def test_no_reachable_machine_falls_back_to_the_local_gate(self):
        done = self.gate("--remote", "auto", "echo here; exit 4", FAKE_HC_MACHINES="")
        self.assertEqual((done.returncode, done.stdout), (4, "here\n"), done.stderr)
        self.assertIn("running on caller-box's gate instead", done.stderr)
        down = self.gate("--remote", "auto", "echo here", FAKE_HC_DOWN="bot-a,bot-b")
        self.assertEqual((down.returncode, down.stdout), (1, ""))
        self.assertIn("cannot run remotely:", down.stderr)
        config = self.local / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "remote_order": ["caller-box"]}))
        done = self.gate("--remote", "auto", "echo here")
        self.assertEqual(done.stdout, "here\n")
        self.assertIn("remote_order lists no machine but caller-box", done.stderr)

    def test_a_named_machine_that_cannot_run_it_fails_with_the_reason(self):
        done = self.gate("--remote", "bot-a", "echo here", FAKE_HC_DOWN="bot-a")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("cannot run remotely: bot-a: exit 1: hc: machine is not connected", done.stderr)

    def test_network_is_refused(self):
        done = self.gate("--remote", "bot-a", "--net", "echo here")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("remote runs have no network; run locally if a test needs it", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])
        done = self.gate("--net", "echo here")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("a local run already has the network, so drop --net", done.stderr)

    @unittest.skipUnless(USER_SYSTEMD, "needs a user systemd manager")
    def test_the_command_runs_in_the_runs_own_unit_while_the_hosts_gate_holds_a_slot(self):
        units = self.bots["bot-a"] / ".config/systemd/user"
        units.mkdir(parents=True)
        (units / "gate.slice").write_text("[Slice]\n")  # so the bot's gate runs what it admits in a scope of gate.slice
        state = self.bots["bot-a"] / ".local/state/resource-gate/heavy-1.json"
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_real_systemd": True}))
        env = dict(self.env)
        done = subprocess.run([sys.executable, str(GATE), "run", "--remote", "bot-a",
                               f"cat /proc/$$/cgroup; cat {state}"],
                              cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        lines = done.stdout.splitlines()
        self.assertRegex(lines[0], r"/gate-background\.slice/gate-remote-[0-9]{8}T[0-9]{6}-[0-9a-f]{8}\.service$")
        lease = json.loads(lines[1])
        self.assertEqual((lease["pool"], lease["name"]), ("heavy", "telegram-control@caller-box"))
        self.assertFalse(state.exists())
        self.assertEqual(self.leftovers("bot-a"), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux launches every remote run in a systemd unit")
    def test_a_linux_host_whose_systemd_run_fails_refuses_the_run(self):
        fake = self.root / "fake-bin"
        fake.mkdir()
        (fake / "systemd-run").write_text("#!/bin/sh\necho 'Failed to connect to bus' >&2\nexit 1\n")
        (fake / "systemd-run").chmod(0o755)
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_real_systemd": True}))
        env = dict(self.env)
        env["PATH"] = f"{fake}:{env['PATH']}"
        done = subprocess.run([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo ran"],
                              cwd=self.repo, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn("could not start the run on bot-a: systemd-run failed on", done.stderr)
        self.assertIn("(Failed to connect to bus); refusing to run without the unit's MemoryMax and TasksMax", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_only_tooling_repos_may_run_remotely(self):
        subprocess.run(["git", "-C", str(self.repo), "remote", "set-url", "origin", "git@github.com:x/private-app.git"], check=True)
        done = self.gate("--remote", "bot-a", "true")
        self.assertEqual(done.returncode, 1)
        self.assertIn("only for the tooling repos", done.stderr)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_excess_combined_output_stops_only_the_job_and_reports_the_limit(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_log_bytes": 4096}))
        done = self.gate("--remote", "bot-a",
                         "python3 -c 'import os,time; os.write(1,b\"a\"*2300); os.write(2,b\"b\"*2300); time.sleep(40)'")
        self.assertEqual(done.returncode, gate.REMOTE_OUTPUT_EXCEEDED, done.stderr)
        self.assertEqual(len(done.stdout.encode()), 4096)
        self.assertIn("aaa", done.stdout)
        self.assertIn("bbb", done.stdout)
        self.assertIn("remote output exceeded the 4096-byte log limit", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])
        followup = self.gate("--remote", "bot-a", "echo next-job")
        self.assertEqual((followup.returncode, followup.stdout), (0, "next-job\n"), followup.stderr)

    def test_time_limit_ends_the_run_and_cleans_up(self):
        done = self.gate("--remote", "bot-a", "--time-limit", "0.03", "sleep 30")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("time limit of 1s", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_remote_refusal_is_relayed(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**OVERLOADED, "heavy_slots": 1}))
        done = self.gate("--remote", "bot-a", "true")
        self.assertEqual(done.returncode, gate.REFUSED)
        self.assertIn("heavy work refused", done.stdout)
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_killing_the_caller_stops_the_remote_command_and_cleans_up(self):
        caller = subprocess.Popen([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo $$; exec sleep 60"],
                                  cwd=self.repo, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        pid = int(caller.stdout.readline())
        self.assertTrue(gate.alive(pid))
        caller.send_signal(signal.SIGTERM)
        self.assertEqual(caller.wait(timeout=40), 128 + signal.SIGTERM)
        caller.stdout.close()
        caller.stderr.close()
        deadline = time.time() + 10
        while gate.alive(pid) and time.time() < deadline:
            time.sleep(0.1)
        self.assertFalse(gate.alive(pid))
        self.assertEqual(self.leftovers("bot-a"), [])

    def test_a_caller_that_stops_polling_ends_the_remote_run_and_its_run_dir(self):
        config = self.bots["bot-a"] / ".config/resource-gate/config.json"
        config.write_text(json.dumps({**RELAXED, "heavy_slots": 1, "test_heartbeat_s": 3}))
        env = dict(self.env)
        caller = subprocess.Popen([sys.executable, str(GATE), "run", "--remote", "bot-a", "echo $$; exec sleep 60"],
                                  cwd=self.repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        pid = int(caller.stdout.readline())
        caller.kill()
        caller.wait()
        caller.stdout.close()
        deadline = time.time() + 30
        while (gate.alive(pid) or self.leftovers("bot-a")) and time.time() < deadline:
            time.sleep(0.2)
        self.assertFalse(gate.alive(pid))
        self.assertEqual(self.leftovers("bot-a"), [])


class SandboxTest(unittest.TestCase):
    def test_bwrap_shows_only_usr_some_of_etc_and_the_scratch_dir(self):
        work = Path("/scratch/run")
        with unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bwrap"), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            argv = gate.sandbox_argv(work)
        binds = [argv[i + 1] for i, arg in enumerate(argv) if arg in ("--bind", "--ro-bind", "--ro-bind-try")]
        self.assertEqual(binds, ["/usr", *(f"/etc/{name}" for name in gate.SANDBOX_ETC), str(work / "tree")])
        self.assertNotIn("--bind", argv)
        mount = argv.index("--size")
        self.assertEqual(argv[mount:mount + 4], ["--size", str(gate.REMOTE_WORKSPACE_BYTES), "--tmpfs", "/tmp"])
        self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "--remount-ro"], ["/", "/dev", "/proc"])
        self.assertEqual([argv[i + 1] for i, arg in enumerate(argv) if arg == "--tmpfs"], ["/tmp"])
        self.assertEqual(argv[argv.index(str(work / "tree")) + 1], "/tmp/.gate/input")
        self.assertIn("--disable-userns", argv)
        for flag in ("--unshare-user", "--unshare-net", "--unshare-pid", "--clearenv", "--die-with-parent"):
            self.assertIn(flag, argv)
        self.assertNotIn("--unshare-user-try", argv)  # RLIMIT_NPROC counts per user namespace
        self.assertNotIn("--share-net", argv)
        self.assertEqual(argv[:3], ["env", "-i", "/usr/bin/bwrap"])  # bwrap is PID 1 inside; its environ is visible
        env = {argv[i + 1]: argv[i + 2] for i, arg in enumerate(argv) if arg == "--setenv"}
        self.assertEqual(env["HOME"], "/tmp/.gate/home")
        self.assertEqual(env["TMPDIR"], "/tmp")
        with unittest.mock.patch.object(gate.shutil, "which", return_value="/usr/bin/bwrap"), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            limited = gate.sandbox_argv(work, (gate.memory_bytes("2G"), 512))
        self.assertEqual(limited[len(argv):], ["--", "prlimit", f"--as={2 << 30}", "--nproc=512", "--"])

    def test_a_node_linked_from_outside_usr_shows_only_its_own_install(self):
        root = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, root)
        (root / "opt/node-v1/bin").mkdir(parents=True)
        (root / "opt/node-v1/bin/node").touch()
        (root / "opt/other").mkdir()
        (root / "node").symlink_to(root / "opt/node-v1/bin/node")
        which = lambda name, path=None: str(root / "node") if name == "node" else "/usr/bin/bwrap"
        with unittest.mock.patch.object(gate.shutil, "which", side_effect=which), \
                unittest.mock.patch.dict(os.environ, {"GATE_REMOTE_SANDBOX": "bwrap"}):
            argv = gate.sandbox_argv(Path("/scratch/run"))
        self.assertIn(["--ro-bind", str(root / "opt/node-v1"), str(root / "opt/node-v1")],
                      [argv[i:i + 3] for i in range(len(argv))])
        self.assertNotIn(str(root / "opt"), argv)

    def test_a_remote_unit_must_enforce_memory_process_and_swap_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            group = Path(tmp)
            limits = {"memory.max": str(2 << 30), "pids.max": "512", "memory.swap.max": "0"}
            for name, value in limits.items():
                (group / name).write_text(value)
            with unittest.mock.patch.object(gate, "remote_cgroup", return_value=group), \
                    unittest.mock.patch.object(gate, "settings", return_value=gate.DEFAULTS):
                gate.require_remote_unit("fixture")
                for name, wrong in (("memory.max", "max"), ("pids.max", "1024"), ("memory.swap.max", "1")):
                    with self.subTest(name=name):
                        (group / name).write_text(wrong)
                        with self.assertRaises(ValueError):
                            gate.require_remote_unit("fixture")
                        (group / name).write_text(limits[name])

    def test_memory_sizes_read_like_systemds(self):
        self.assertEqual([gate.memory_bytes(v) for v in ("2G", "512M", "1.5G", "4096", 1024)],
                         [2 << 30, 512 << 20, 3 << 29, 4096, 1024])
        with self.assertRaises(ValueError):
            gate.memory_bytes("lots")

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_workspace_home_and_tmp_share_a_budget_and_leave_host_tree_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            (work / "tree/old").write_text("test")
            with unittest.mock.patch.object(gate, "REMOTE_WORKSPACE_BYTES", 1 << 20):
                argv = gate.sandbox_argv(work)
            script = ("mkdir -p /tmp/.gate/tree /tmp/.gate/home; "
                      "test \"$(realpath \"$TMPDIR\")\" = /tmp; "
                      "test -f /tmp/.gate/input/old; "
                      "if touch /tmp/.gate/input/new; then exit 1; fi; "
                      "dd if=/dev/zero of=/tmp/.gate/tree/a bs=1024 count=700 status=none; "
                      "dd if=/dev/zero of=$HOME/b bs=1024 count=200 status=none; "
                      "! dd if=/dev/zero of=/tmp/c bs=1024 count=200 status=none")
            out = subprocess.run([*argv, "sh", "-ec", script], capture_output=True, text=True, timeout=20)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("No space left on device", out.stderr)
            self.assertEqual(sorted(p.name for p in (work / "tree").iterdir()), ["old"])

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_bwrap_hides_home_and_network(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            script = ("import os, socket\nprint(os.path.exists(%r))\nprint(repr(open('/proc/1/environ').read()))\n"
                      "try:\n    socket.create_connection(('1.1.1.1', 53), 2)\nexcept OSError:\n    print('offline')") % str(Path.home())
            out = subprocess.run([*gate.sandbox_argv(work), "python3", "-c", script],
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual((out.returncode, out.stdout), (0, "False\n''\noffline\n"), out.stderr)

    @unittest.skipUnless(gate.LINUX and shutil.which("bwrap") and not gate.sandbox_problem(), "needs a working bwrap")
    def test_bwrap_limits_processes_and_address_space_and_shows_the_cgroup(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            (work / "tree").mkdir()
            script = ("import resource\nfor name in ('RLIMIT_NPROC', 'RLIMIT_AS'):\n"
                      "    print(*resource.getrlimit(getattr(resource, name)))\nprint(open('/proc/self/cgroup').read().strip())")
            out = subprocess.run([*gate.sandbox_argv(work, (1 << 30, 64)), "python3", "-c", script],
                                 capture_output=True, text=True, timeout=20)
        self.assertEqual(out.stdout.splitlines()[:2], ["64 64", f"{1 << 30} {1 << 30}"], out.stderr)
        self.assertEqual(out.stdout.splitlines()[2], Path("/proc/self/cgroup").read_text().strip())  # no cgroup namespace


if __name__ == "__main__":
    unittest.main()

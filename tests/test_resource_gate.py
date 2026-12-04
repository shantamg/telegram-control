import argparse
import base64
import contextlib
import fcntl
import importlib.util
import io
import json
import os
from pathlib import Path
import random
import re
import shlex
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


# Every fake credential is assembled at runtime, so no literal in this file has a token's shape for push
# protection or a secret scanner to find (test_no_literal_in_this_file_has_a_token_shape checks this file).
LOWER = "abcdefghijklmnopqrstuvwxyz"
UPPER = LOWER.upper()
PW = "hunter" + "2"
FAKE = {
    "github": "gh" + "p_" + LOWER + "0123",
    "telegram": "1234567" + "89:" + "AA" + UPPER[:16] + LOWER[:17],
    "stripe": "s" + "k_" + "live_" + LOWER[:20] + "4321",
    "google": "AI" + "za" + "Sy" + UPPER[:16] + LOWER[:17],
    "huggingface": "h" + "f_" + UPPER[:17] + LOWER[:17],
    "npm": "n" + "pm_" + LOWER[:18] + UPPER[:18],
    "pypi": "py" + "pi-" + "AgEI" + LOWER[:24] + UPPER[:24],
    "jwt": ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=")
                    for part in (b'{"alg":"HS256"}', b'{"sub":"x"}', b"BaselineSecretValueAbcdef")),
    "password": PW,
    "phrase": "correct" + "horse",
}
TELEGRAM_URL = "https://api.telegram.org/bot" + FAKE["telegram"] + "/getMe"
WATCH = GATE.parent / "runaway-watch.py"
# One-string commands whose first word named a value under the earlier parsing summary: redirections,
# assignments, command substitutions and a non-ASCII space inside a -c assignment.
ADVERSARIAL = [
    "2>/tmp/SECRETLOGNAME sleep 2", "X=$(echo SECRETVALUE x) sleep 2", "K+=/x/SECRETV sleep 2", ">/x/SECRETA prog",
    ">>/x/SECRETB prog", "</x/SECRETC prog", "&>/x/SECRETD prog", "arr[0]=/x/SECRETE prog", "X=`echo SECRETF` prog",
    "sh -c 'PASSPHRASE=correct\u00a0SECRETHORSE env'", "/x/SECRETG\u2003npm test", "npm\x0bSECRETH",
]


def summarize_source(path: Path) -> str:
    """The source text from `PROGRAMS = frozenset(` to the end of `summarize`."""
    text = path.read_text()
    start = text.index("\nPROGRAMS = frozenset(") + 1
    body = text.index("\n", text.index("\ndef summarize(", start) + 1)
    return text[start:re.compile(r"^\S", re.M).search(text, body).start()].rstrip("\n")


def only_listed_words(summary: str) -> bool:
    """Whether a summary is `[program]`, `[other]` or `program [verb] [(+N args)]` with listed words only."""
    programs = gate.PROGRAMS | {"other"}
    bracket = re.fullmatch(r"\[(.*)\]", summary)
    if bracket:
        return bracket.group(1) in programs
    match = re.fullmatch(r"(\S+)(?: (\S+))?(?: \(\+([1-9][0-9]*) args?\))?", summary)
    return bool(match) and match.group(1) in programs and match.group(2) in (None, *gate.VERBS) and (
        match.group(3) is None or summary.endswith("arg)" if match.group(3) == "1" else "args)"))


class CommandSummaryTest(unittest.TestCase):
    """A command is stored and shown as `program [verb] (+N args)`, built only from the PROGRAMS and VERBS lists."""

    SUMMARIES = [
        (["npm", "run", "dev"], "npm run (+1 arg)"),
        (["/usr/bin/python3", "-m", "pytest", "-x", "tests/unit"], "python3 (+4 args)"),
        (["cargo", "build", "--release"], "cargo build (+1 arg)"),
        (["/opt/acme/bin/deploy-tool", "build", "x"], "other build (+1 arg)"),
        (["mysql", "-uroot", "-p" + PW, "app"], "other (+3 args)"),
        (["npm run build /Users/x/clients/ACMECORP"], "npm run (+2 args)"),
    ]
    # How `gate run` and `gate job` describe their own command: a one-string command by its words.
    RUNS = [
        (["npm test"], "npm test"),
        (["npx jest src/a.test.ts"], "npx (+2 args)"),
        (["PORT=1 CI=true pnpm run build"], "other (+4 args)"),
        (["python3", "-m", "pytest", "tests/test_x.py"], "python3 (+3 args)"),
        (["cd app && npm test"], "other (+4 args)"),
        (["sleep 2"], "sleep (+1 arg)"),
        ([""], "[other]"),
    ]

    @staticmethod
    def forms(secret):
        """Command shapes that leaked through pattern redaction, each carrying `secret`."""
        return [
            ["tool", secret], ["tool", "--key", secret], ["tool", "-k", secret], ["tool", "-p" + secret],
            ["tool", "--opaque=" + secret], ["curl", "-u", "admin:" + secret, "https://x"], ["curl", "-uadmin:" + secret],
            ["node", "app.js", secret], ["node", "--inspect", secret, "app.js"], ["python3", "-W", secret, "x.py"],
            ["python3", "-c", "print('" + secret + "')"], ["bash", "-s", secret],
            ["bash", "-c", "curl -u admin:" + secret + " https://x"], ["bash", "-c", "TOKEN=" + secret + " node x.js"],
            ["npm", "--_authToken", secret, "publish"], ["npx", "--registry", secret, "pkg"],
            ["env", "API_TOKEN=" + secret, "node", "x.js"], ["psql", "postgres://admin:" + secret + "@db/app"],
            ["redis-cli", "-a", secret, "ping"], ["zip", "-P", secret, "out.zip", "f"],
            ["docker", "run", "-e", "DB_PASSWORD=" + secret + " horse", "img"],
            ["curl", "https://api.telegram.org/bot" + secret + "/sendMessage"],
            ["curl", "-H", "Authorization: Bearer " + secret], ["twine", "upload", "-p", secret, "dist/x"],
            ["sh -c " + shlex.quote("curl -u admin:" + secret + " https://x")],
            ["docker run -e \"DB_PASSWORD=" + secret + " horse\" img"],
            ["curl 'https://api.telegram.org/bot" + secret + "/getMe' && echo done"],
            ["STRIPE_KEY=" + secret + " node pay.js"], ["/srv/" + secret + "/bin/tool", "run"], [secret + " run x"],
        ]

    def test_a_summary_names_a_listed_program_and_verb_and_counts_the_rest(self):
        for argv, expected in self.SUMMARIES:
            with self.subTest(argv=argv):
                self.assertEqual(gate.summarize(argv, argv[0][:15]), expected)
        self.assertEqual(gate.summarize([], "node"), "[node]")
        self.assertEqual(gate.summarize([], "kworker/0:1"), "[other]")

    def test_a_runs_own_command_is_summarized_by_its_words(self):
        for command, expected in self.RUNS:
            with self.subTest(command=command):
                self.assertEqual(gate.command_summary(command), expected)

    def test_every_summary_is_made_of_listed_words_and_a_count(self):
        corpus = [argv for secret in FAKE.values() for argv in self.forms(secret)] + [[case] for case in ADVERSARIAL]
        pick = random.Random(35)
        alphabet = [*FAKE.values(), *sorted(gate.PROGRAMS)[:12], *sorted(gate.VERBS)[:12], "-", "--", "-c", "a b",
                    "K=v", "x/y.py", "/a/npm", "npm\u00a0" + PW, "", "\u00e9", "\t", "\n", "\u2003", "SECRETZ"]
        corpus += [[pick.choice(alphabet) for _ in range(pick.randint(1, 12))] for _ in range(3000)]
        corpus += [["".join(pick.choice(alphabet) for _ in range(pick.randint(1, 6)))] for _ in range(1000)]
        for argv in corpus:
            for summary in (gate.summarize(argv, argv[0][:15]), gate.command_summary(argv), gate.summarize([], argv[0])):
                with self.subTest(argv=argv, summary=summary):
                    self.assertTrue(only_listed_words(summary))
                    self.assertEqual(gate.summary_of({"summary": summary}), summary)
                    self.assertNotIn("SECRET", summary)
                    for secret in FAKE.values():
                        self.assertNotIn(secret[:6], summary)

    def test_summaries_are_linear_on_long_arguments(self):
        shapes = {"dotted": "a." * 65536, "dashes": "-" * 131072, "options": "-a " * 43690, "quotes": "'" * 131072,
                  "spaces": "a" + " " * 131070 + "b", "assignments": "a=" * 65536}
        for name, text in shapes.items():
            with self.subTest(name):
                for _ in range(3):
                    began = time.perf_counter()
                    gate.command_summary([text])
                    gate.summarize(["node", *text.split(" ")[:20000], text], "node")
                    took = time.perf_counter() - began
                    if took < 0.3:
                        break
                self.assertLess(took, 0.3)

    @unittest.skipUnless(WATCH.is_file(), "deploy/runaway-watch.py is not in this checkout")
    def test_the_gate_and_runaway_watch_summarize_alike(self):
        self.assertEqual(summarize_source(GATE), summarize_source(WATCH))
        spec = importlib.util.spec_from_file_location("runaway_watch_copy", WATCH)
        watch = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watch)
        table = [argv for argv, _ in self.SUMMARIES + self.RUNS] + [argv for secret in FAKE.values()
                                                                    for argv in self.forms(secret)]
        pick = random.Random(35)
        alphabet = ["-", "--", "-c", "-m", "-e", "-pX", "--a=b", "x/y.py", "run", "exec", "sh", "bash", "python3",
                    "node", "npm", "uv", "a b", "K=v", "--eval", "-lc", "", "\u00e9", "\u00a0"]
        table += [[pick.choice(alphabet) for _ in range(pick.randint(1, 12))] for _ in range(2000)]
        for argv in table:
            with self.subTest(argv=argv):
                self.assertEqual(gate.summarize(argv, argv[0][:15]), watch.summarize(argv, argv[0][:15]))

    def test_no_literal_in_this_file_has_a_token_shape(self):
        text = Path(__file__).read_text()
        for shape in (r"AKIA[0-9A-Z]{16}", r"gh[pousr]_[A-Za-z0-9]{20,}", r"\bsk-[A-Za-z0-9_-]{16,}", r"sk_live_\w+",
                      r"xox[abposr]-[A-Za-z0-9-]{10,}", r"eyJ[A-Za-z0-9_-]{8,}\.", r"\b[0-9a-f]{32,}\b",
                      r"AIza[\w-]{20,}", r"\bhf_\w{20,}", r"\bnpm_\w{20,}", r"pypi-\w{20,}", r"\d{8,}:AA[\w-]{20,}"):
            with self.subTest(shape=shape):
                self.assertEqual(re.findall(shape, text), [])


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

    def test_a_job_waiter_keeps_its_command_file_across_a_gate_update(self):
        home = Path(self.directory.name) / "home"
        installed = home / ".local/share/herdr-tools/resource-gate.py"
        installed.parent.mkdir(parents=True)
        installed.write_text(GATE.read_text())
        env = {**self.env, "HOME": str(home)}
        holder = subprocess.Popen([sys.executable, str(installed), "run", "--pool", "job", "--name", "holder", "--",
                                   "sleep", "8"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.await_status("holder")
        path = Path(self.env["XDG_STATE_HOME"]) / "resource-gate/jobs/render.x.cmd"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(["echo", "ran"]))
        waiter = subprocess.Popen([sys.executable, str(installed), "run", "--wait", "--pool", "job", "--name", "render",
                                   "--command-file", str(path)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True)
        time.sleep(2)
        installed.write_text(GATE.read_text() + "\n# updated\n")
        out, err = waiter.communicate(timeout=60)
        holder.wait()
        self.assertEqual((waiter.returncode, out.strip()), (0, "ran"), err)
        self.assertIn("updated while waiting", err)
        self.assertFalse(path.exists())

    def job_file(self, command):
        path = Path(self.env["XDG_STATE_HOME"]) / "resource-gate/jobs/render.abcd1234.cmd"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(command))
        return path

    def job_run(self, path, *options, **popen):
        return subprocess.Popen([sys.executable, str(GATE), "run", *options, "--pool", "job", "--name", "render",
                                 "--command-file", str(path)], env=self.env, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, **popen)

    @staticmethod
    def held(path):
        """Whether a run holds the command file's flock."""
        fd = os.open(path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def await_held(self, path):
        deadline = time.time() + 20
        while not self.held(path):
            self.assertLess(time.time(), deadline, "the run never held its command file")
            time.sleep(0.05)

    @staticmethod
    def age(path, seconds=120):
        old = time.time() - seconds
        os.utime(path, (old, old))

    def job_holder(self):
        holder = subprocess.Popen([sys.executable, str(GATE), "run", "--pool", "job", "--name", "holder", "--",
                                   "sleep", "30"], env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        self.await_status("holder")
        return holder

    def test_a_job_run_stopped_by_term_hup_or_quit_leaves_no_command_file(self):
        holder = self.job_holder()
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            with self.subTest("queued", signal=signum):
                path = self.job_file(["echo", "ran"])
                waiter = self.job_run(path, "--wait")
                self.await_status("wait:job")
                waiter.send_signal(signum)
                waiter.wait(timeout=30)
                self.assertEqual((waiter.returncode, path.exists()), (128 + signum, False))
        holder.kill()
        holder.wait()
        path = self.job_file(["sleep", "30"])
        running = self.job_run(path)
        self.await_status("render")
        running.send_signal(signal.SIGTERM)  # forwarded to the command, which ends; the run then exits
        running.wait(timeout=30)
        self.assertEqual((running.returncode, path.exists()), (128 + signal.SIGTERM, False))

    def test_a_killed_job_runs_command_file_is_swept_once_no_run_holds_it(self):
        holder = self.job_holder()
        path = self.job_file(["echo", "ran"])
        waiter = self.job_run(path, "--wait")
        self.await_status("wait:job")
        waiter.kill()
        waiter.wait()
        self.assertNotIn("wait:job", self.gate("status").stdout)
        self.assertTrue(path.exists())  # under a minute old: it may still be awaiting its run
        self.age(path)
        self.gate("status")
        self.assertFalse(path.exists())
        holder.kill()
        holder.wait()
        path = self.job_file(["sleep", "3"])
        running = self.job_run(path)
        self.await_status("render")
        running.kill()
        running.wait()
        self.age(path)
        self.assertNotIn("render", self.gate("status").stdout)
        self.assertFalse(path.exists())

    def test_with_the_gate_off_a_killed_job_runs_file_is_swept_and_a_live_ones_never(self):
        self.assertEqual(self.gate("off", "testing").returncode, 0)
        path = self.job_file(["sleep", "30"])
        running = self.job_run(path, start_new_session=True)
        def stop_group():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(running.pid, signal.SIGKILL)
            running.wait()
        self.addCleanup(stop_group)
        self.await_held(path)
        self.age(path)
        self.gate("status")
        self.assertTrue(path.exists())
        running.kill()  # SIGKILL: no cleanup runs, and no lease was ever written
        running.wait()
        self.gate("status")
        self.assertFalse(path.exists())

    def test_a_command_file_awaiting_its_run_is_kept_for_a_minute(self):
        path = self.job_file(["echo", "ran"])
        self.gate("status")
        self.assertTrue(path.exists())
        self.age(path, 50)
        self.gate("status")
        self.assertTrue(path.exists())
        self.age(path, 70)
        self.gate("status")
        self.assertFalse(path.exists())

    def test_a_job_run_under_nohup_keeps_ignoring_hup(self):
        holder = self.job_holder()
        path = self.job_file(["echo", "ran"])
        waiter = self.job_run(path, "--wait", preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
        self.await_status("wait:job")
        waiter.send_signal(signal.SIGHUP)
        time.sleep(1)
        self.assertIsNone(waiter.poll())
        waiter.send_signal(signal.SIGTERM)
        waiter.wait(timeout=30)
        self.assertEqual((waiter.returncode, path.exists()), (128 + signal.SIGTERM, False))
        holder.kill()
        holder.wait()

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

    def test_a_waiting_run_shows_a_summary_of_its_command_and_runs_it_unchanged(self):
        holder = self.hold_slot("4")
        out = Path(self.directory.name) / "out"
        waiter = subprocess.Popen([sys.executable, str(GATE), "run", "--wait", "--name", "deployer", "--",
                                   "sh", "-c", f"echo deploy --token {PW} > {out}"],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.await_status("deployer")
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        [marker] = state.glob("wait-*.json")
        shown = [self.gate("status").stdout, self.gate("status", "--json").stdout, marker.read_text(),
                 *(path.read_text() for path in state.glob("heavy-*.json"))]
        self.assertIn("sh (+2 args)", shown[0])
        self.assertEqual([text for text in shown if PW in text], [])
        # An older gate reads lease["command"]; it finds the summary there, never the command.
        records = [json.loads(text) for text in shown[2:]]
        self.assertEqual([record["command"] for record in records], [record["summary"] for record in records])
        self.assertEqual(len(records), 2)
        _, err = waiter.communicate(timeout=60)
        holder.wait()
        self.assertEqual(waiter.returncode, 0, err)
        self.assertEqual(out.read_text(), f"deploy --token {PW}\n")

    def test_a_one_string_command_names_no_word_of_its_own_in_a_lease_or_status(self):
        holder = self.hold_slot()
        waiters = [subprocess.Popen([sys.executable, str(GATE), "run", "--wait", "--name", f"w{i}", case],
                                    env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                   for i, case in enumerate(ADVERSARIAL)]
        try:
            state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
            deadline = time.time() + 30
            while len(list(state.glob("wait-*.json"))) < len(ADVERSARIAL):
                self.assertLess(time.time(), deadline, "the waiters never queued")
                time.sleep(0.1)
            status, as_json = self.gate("status").stdout, self.gate("status", "--json").stdout
            files = [path.read_text() for path in state.glob("*.json")]
            for text in (status, as_json, *files):
                self.assertNotIn("SECRET", text)
            summaries = {lease["name"]: lease["summary"] for lease in json.loads(as_json)["leases"]}
            self.assertEqual([summaries[f"w{i}"] for i in range(len(ADVERSARIAL))],
                             ["other (+2 args)", "other (+4 args)", "other (+2 args)", *["other (+1 arg)"] * 5,
                              "other (+2 args)", "sh (+3 args)", "other test", "other"])
        finally:
            for process in (*waiters, holder):
                process.kill()
                process.wait()

    def test_kill_switch_passes_everything(self):
        self.limits(OVERLOADED)
        self.gate("off", "testing")
        self.assertIsNone(self.hook("npx jest"))
        self.assertEqual(self.gate("run", "--", "true").returncode, 0)
        self.gate("on")
        self.assertEqual(self.gate("run", "--", "true").returncode, gate.REFUSED)

    def test_a_stored_summary_is_shown_only_when_made_of_listed_words(self):
        """Builds a0c270e..e99b73d stored a parser's summary, which could name a script or option."""
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        state.mkdir(parents=True)
        logged = [({"summary": "node rotate-acme.js --token"}, "other"), ({"summary": "[acme-q3-rotate]"}, "other"),
                  ({"summary": "npm acme", "command": "python3 -m acme_deploy run"}, "python3 (+3 args)"),
                  ({"summary": "npm (+1 args)"}, "other"), ({"summary": "npm run (+1 arg)"}, "npm run (+1 arg)"),
                  ({"summary": "[node]"}, "[node]"), ({"summary": "other test (+2 args)"}, "other test (+2 args)")]
        with (state / "memory.jsonl").open("w") as stream:
            for number, (fields, _) in enumerate(logged):
                stream.write(json.dumps({"cwd": f"/w/d{number}", "peak_bytes": GiB, **fields}) + "\n")
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        held = {"heavy-1.json": ({"pool": "heavy", "slot": 1, "summary": "node deploy-acme.js",
                                  "command": "node deploy-acme.js"}, "node (+1 arg)"),
                f"wait-{holder.pid}.json": ({"pool": "wait:heavy", "slot": None, "summary": "acme-q3-rotate"}, "other")}
        for name, (fields, _) in held.items():
            (state / name).write_text(json.dumps({"pid": holder.pid, "terminal": "t5r", "name": "old", "cwd": "/w/app",
                                                  "started": time.time(), **fields}))
        report, status, as_json = (self.gate(*args).stdout for args in (("mem-report",), ("status",), ("status", "--json")))
        for number, (_, shown) in enumerate(logged):
            [line] = [line for line in report.splitlines() if f"/w/d{number}  " in line]
            self.assertEqual(line.rpartition(f"/w/d{number}  ")[2], shown)
        self.assertEqual({lease["pool"]: lease["summary"] for lease in json.loads(as_json)["leases"]},
                         {"heavy": "node (+1 arg)", "wait:heavy": "other"})
        self.assertIn("node (+1 arg)", status)
        for text in (report, status, as_json):
            self.assertNotIn("acme", text.lower())

    def test_a_terminal_id_not_shaped_like_one_is_stored_and_shown_as_a_question_mark(self):
        state = Path(self.env["XDG_STATE_HOME"]) / "resource-gate"
        for terminal in ("t5r ACME secret", "t5r\udcff\udcfeACME"):
            with self.subTest(terminal=terminal):
                self.env["HC_TERMINAL_ID"] = terminal
                holder = self.hold_slot("5")
                try:
                    shown = [self.gate("status").stdout, self.gate("status", "--json").stdout,
                             (state / "heavy-1.json").read_text()]
                finally:
                    holder.kill()
                    holder.wait()
                self.assertEqual([lease["terminal"] for lease in json.loads(shown[1])["leases"]], ["?"])
                self.assertEqual(json.loads(shown[2])["terminal"], "?")
                self.assertEqual([text for text in shown if "ACME" in text], [])

    def test_a_missing_or_unrunnable_program_exits_like_a_shell_and_names_no_path(self):
        unrunnable = Path(self.directory.name) / "acme-tool"
        unrunnable.write_text("#!/bin/sh\n")
        unrunnable.chmod(0o644)
        cases = (("/x/acme-missing/tool", 127, "gate: program not found"),
                 (str(unrunnable), 126, "gate: program cannot be run"))
        for switch in ("off", "on"):
            self.gate(switch, "test")
            for program, code, message in cases:
                with self.subTest(gate=switch, program=program):
                    ran = self.gate("run", "--", program, "arg")
                    self.assertEqual((ran.returncode, ran.stderr.strip()), (code, message))
        for program, code, message in cases:
            err = io.StringIO()
            with self.subTest(job=program), contextlib.redirect_stderr(err):
                self.assertEqual(gate.run_directly([program], True), code)
            self.assertEqual(err.getvalue().strip(), message)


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
                                     "max_wait": None, "mem": None, "command_file": None, **options})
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
        self.assertEqual(gate.finish_run(record, sidecar, 1, time.time() - 5, None), 1)
        self.assertFalse(sidecar.exists())
        [entry] = self.log_entries()
        self.assertEqual(set(entry), {"ts", "host", "pool", "terminal", "cwd", "summary", "peak_bytes",
                                      "duration_s", "exit", "limit_bytes", "oom_kill"})
        self.assertEqual((entry["pool"], entry["summary"], entry["peak_bytes"], entry["exit"], entry["cwd"]),
                         ("heavy", "npm test", 2 * GiB, 1, os.getcwd()))
        self.assertAlmostEqual(entry["duration_s"], 5, delta=1)

    def test_memory_kill_is_reported_neutrally_and_keeps_the_exit_status(self):
        for limit, line in ((8 * GiB, "gate: a process in npm test was killed for memory (peak 8G, limit 8G)."),
                            (None, "gate: a process in npm test was killed for memory (peak 8G).")):
            with self.subTest(limit=limit):
                sidecar = self.sidecar(peak_bytes=8 * GiB, oom_kill=1)
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = gate.finish_run(gate.lease_record("heavy", "app", "npm test"), sidecar, 137, time.time(),
                                           limit)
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
        self.assertEqual(gate.finish_run(record, self.state / "scopes/9.json", 0, time.time(), None), 0)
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
            gate.log_peak({"cwd": "/w/app", "summary": "npm test", "pool": "heavy", "peak_bytes": peak * GiB})
        for peak in (1, 3):
            gate.log_peak({"cwd": "/w/app", "summary": "npx (+1 arg)", "pool": "heavy", "peak_bytes": peak * GiB})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.mem_report(argparse.Namespace(top=20)), 0)
        lines = out.getvalue().splitlines()
        npm = next(line for line in lines if "npm test" in line)
        tsc = next(line for line in lines if "npx (+1 arg)" in line)
        self.assertEqual(npm.split()[:4], ["20", "10G", "19G", "20G"])
        self.assertEqual(tsc.split()[:4], ["2", "1G", "3G", "3G"])
        self.assertLess(lines.index(npm), lines.index(tsc))

    def test_mem_report_skips_a_line_that_is_not_an_object(self):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "memory.jsonl").write_text('[1, 2]\n"text"\n7\nnull\n')
        gate.log_peak({"cwd": "/w/app", "summary": "npm test", "pool": "heavy", "peak_bytes": GiB})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(gate.mem_report(argparse.Namespace(top=20)), 0)
        self.assertIn("npm test", out.getvalue())

    def test_leases_skip_a_file_that_is_not_an_object_or_has_no_int_pid(self):
        self.state.mkdir(parents=True, exist_ok=True)
        for name, text in (("heavy-1", "[1]"), ("heavy-2", '"x"'), ("heavy-3", "{}"), ("heavy-4", '{"pid": "1"}'),
                           ("heavy-5", '{"pid": true}')):
            (self.state / f"{name}.json").write_text(text)
        gate.write_json(self.state / "heavy-6.json", {**gate.lease_record("heavy", "app", "npm test"), "slot": 6})
        self.assertEqual([lease["slot"] for lease in gate.leases()], [6])

    def test_a_job_under_a_held_lease_reports_a_program_it_cannot_start(self):
        unrunnable = self.root / "acme-tool"
        unrunnable.write_text("#!/bin/sh\n")
        unrunnable.chmod(0o644)
        for program, code, message in (("/x/acme-missing/tool", 127, "gate: program not found"),
                                       (str(unrunnable), 126, "gate: program cannot be run")):
            err = io.StringIO()
            with self.subTest(program=program), contextlib.redirect_stderr(err), \
                    mock.patch.object(gate, "held_by_ancestor", return_value=True):
                self.assertEqual(gate.job(argparse.Namespace(name="x", command=["--", program], mem=None)), code)
            self.assertEqual(err.getvalue().strip(), message)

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
        self.assertEqual(inner[-2], "--command-file")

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

    def test_a_finished_run_frees_its_slot(self):
        one_slot = {**{key: value for key, value in RELAXED.items() if key != "mem"}, "heavy_slots": 1}
        with mock.patch.object(gate.shutil, "which", return_value=None):
            self.assertEqual([self.run_gate(["true"], config=one_slot) for _ in range(2)], [0, 0])

    def test_a_jobs_command_is_not_in_its_units_argv(self):
        calls = self.fake_systemd()
        with mock.patch.object(gate, "held_by_ancestor", return_value=False), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.job(argparse.Namespace(name="render", command=["--", "blender", "--key", PW],
                                                         mem=None)), 0)
        [service] = calls
        self.assertEqual([arg for arg in service if PW in arg], [])
        path = Path(service[service.index("--command-file") + 1])
        self.assertEqual((path.parent, stat.S_IMODE(path.stat().st_mode)), (self.state / "jobs", 0o600))
        self.assertEqual(json.loads(path.read_text()), ["blender", "--key", PW])

    def test_a_job_that_systemd_refuses_leaves_no_command_file(self):
        def refuse(args, **_kwargs):
            raise subprocess.CalledProcessError(1, args)

        with mock.patch.object(gate.shutil, "which", return_value="/usr/bin/systemd-run"), \
                mock.patch.object(gate.subprocess, "run", refuse), \
                mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(subprocess.CalledProcessError):
            gate.job(argparse.Namespace(name="render", command=["--", "blender", "--key", PW], mem=None))
        self.assertEqual(list((self.state / "jobs").glob("*")), [])

    def command_file(self, command):
        path = self.state / "jobs" / "render.x.cmd"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(command))
        return path

    def test_a_job_runs_the_command_from_its_file_and_removes_it(self):
        path = self.command_file(["sh", "-c", "exit 4", PW])
        with mock.patch.object(gate.shutil, "which", return_value=None):
            self.assertEqual(self.run_gate([], command_file=str(path), pool="job", name="render"), 4)
        self.assertFalse(path.exists())
        path.write_text("not json")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            self.run_gate([], command_file=str(path), pool="job")
        self.assertIn("start the job again with gate job", str(stopped.exception.code))
        self.assertFalse(path.exists())

    def test_a_command_file_that_cannot_be_removed_never_changes_the_exit_code(self):
        path = self.command_file(["sh", "-c", "exit 4"])
        real = Path.unlink

        def refuse(self, *args, **kwargs):
            if self.suffix == ".cmd":
                raise PermissionError(13, "denied")
            return real(self, *args, **kwargs)

        with mock.patch.object(gate.shutil, "which", return_value=None), mock.patch.object(Path, "unlink", refuse):
            self.assertEqual(self.run_gate([], command_file=str(path), pool="job", name="render"), 4)

    def test_a_job_run_with_the_gate_off_keeps_its_command_out_of_its_own_argv(self):
        gate.OFF.write_text("testing\n")
        path = self.command_file(["sh", "-c", "exit 6"])
        with mock.patch.object(gate.os, "execvp", side_effect=AssertionError("exec")):
            self.assertEqual(self.run_gate([], command_file=str(path), pool="job"), 6)
        self.assertFalse(path.exists())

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
            gate.finish_run(gate.lease_record("heavy", "app", gate.command_summary(["make all\nmake test"])), sidecar, 1,
                            time.time(), None)
        self.assertEqual(err.getvalue().strip(), "gate: a process in make (+3 args) was killed for memory (peak 1G).")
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
                                  wait=False, max_wait=None, mem=None, command_file=None)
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

    def test_systemd_describes_a_scope_by_its_terminal_alone(self):
        """journald and syslog keep the description; the run or job name is free text, so it is left out, and so
        is a terminal not shaped like an HC terminal id."""
        bindir = self.root / "bin"
        bindir.mkdir()
        (bindir / "systemd-run").write_text(FAKE_SYSTEMD_RUN)
        (bindir / "systemd-run").chmod(0o755)
        cases = (("t5r", "gate run t5r", "gate job t5r"), ("t5r ACME secret", "gate run", "gate job"))
        for number, (terminal, run, _) in enumerate(cases):
            log = self.root / f"systemd-run-{number}.log"
            env = {"PATH": f"{bindir}:{os.environ['PATH']}", "SYSTEMD_RUN_LOG": str(log), "HC_TERMINAL_ID": terminal}
            with mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(self.run_gate(["sh", "-c", "exit 0", "deploy --token abc123"], name="app"), 0)
            called = log.read_text().splitlines()
            self.assertEqual([arg for arg in called if arg.startswith("--description")], [f"--description={run}"] * 2)
        calls = self.fake_systemd()
        for terminal, _, job in cases:
            with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": terminal}), \
                    mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()):
                gate.job(argparse.Namespace(name="render", command=["--", "blender", "--key", "k1"], mem=None))
            service = calls.pop()
            self.assertEqual([arg for arg in service[:service.index("--")] if arg.startswith("--description")],
                             [f"--description={job}"])

    def fake_proc(self, pid, argv, comm, environ=b""):
        directory = self.root / "proc" / str(pid)
        directory.mkdir(parents=True)
        (directory / "cmdline").write_bytes(b"".join(arg.encode() + b"\0" for arg in argv))
        (directory / "comm").write_text(comm + "\n")
        (directory / "environ").write_bytes(environ)
        (directory / "cgroup").write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/run-r1.scope\n")

    def test_no_command_value_is_stored_or_shown(self):
        def launch_in_scope(argv, _pool, _limit, sidecar, _swap=None, _description=None):
            gate.write_json(sidecar, {"cgroup": None, "peak_bytes": GiB, "oom_kill": 1})  # as the wrapper would
            return [*argv], None

        err = io.StringIO()
        command = ["sh", "-c", "exit 3", "curl", "-u", "admin:" + PW, TELEGRAM_URL]
        with mock.patch.object(gate, "low_priority", launch_in_scope), contextlib.redirect_stderr(err):
            self.assertEqual(self.run_gate(command, name="app"), 3)
        self.assertEqual(err.getvalue().strip(), "gate: a process in sh (+6 args) was killed for memory (peak 1G).")
        [entry] = self.log_entries()
        self.assertEqual((entry["summary"], "command" in entry), ("sh (+6 args)", False))
        logged = (self.state / "memory.jsonl").read_text()
        written_by_an_older_gate = {"cwd": "/w/app", "command": "deploy --token " + FAKE["github"], "peak_bytes": GiB}
        with (self.state / "memory.jsonl").open("a") as stream:
            stream.write(json.dumps(written_by_an_older_gate) + "\n")
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        gate.write_json(self.state / "heavy-1.json", {
            "pool": "heavy", "slot": 1, "pid": holder.pid, "terminal": "t5r", "name": "old", "cwd": "/w/app",
            "command": "redis-cli -a " + PW + " ping", "started": time.time()})
        self.fake_proc(701, ["node", "app.js", "--token", FAKE["github"]], "node", b"HC_TERMINAL_ID=t7a\0")
        ps = f"{holder.pid} 0.5 sleep\n  701 95.0 node\n  702 50.0 zip\n"
        with mock.patch.object(gate.subprocess, "check_output", return_value=ps), \
                mock.patch.object(gate, "PROC", self.root / "proc"):
            shown = [err.getvalue(), logged,
                     gate.refusal("heavy", ["x"], "", self.cfg, gate.QUEUE_AGAIN)]
        for action, options in ((gate.status, {"json": False}), (gate.status, {"json": True}),
                                (gate.mem_report, {"top": 30})):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                action(argparse.Namespace(**options))
            shown.append(out.getvalue())
        refused, status, as_json, report = shown[2:]
        for expected in ("other (+3 args)", "node (+3 args)", "terminal t7a", "[other]"):
            self.assertIn(expected, refused)
        self.assertIn("other (+3 args)", status)
        self.assertEqual([{key: lease.get(key) for key in ("summary", "command")} for lease in json.loads(as_json)["leases"]],
                         [{"summary": "other (+3 args)", "command": None}])
        self.assertIn("sh (+6 args)", report)
        self.assertIn("other (+2 args)", report)
        for secret in (PW, FAKE["telegram"], FAKE["github"]):
            self.assertEqual([text for text in shown if secret in text], [], secret)

    def test_another_process_is_summarized_from_the_first_4_kb_of_its_command_line(self):
        self.fake_proc(703, ["node", "x.js"] + ["a" * 1000] * 100, "node")
        self.fake_proc(704, [], "kswapd0")
        comms = ("kworker/0:1", "x " + PW, "a=" + PW, "~/.ssh")  # comm is settable by the process itself (prctl)
        for pid, comm in enumerate(comms, 706):
            self.fake_proc(pid, [], comm)
        with mock.patch.object(gate, "PROC", self.root / "proc"):
            self.assertEqual(gate.process_summary(703), "node (+6 args)")
            self.assertEqual(gate.process_summary(704, "kswapd0"), "[other]")
            self.assertEqual([gate.process_summary(pid) for pid in range(706, 706 + len(comms))],
                             ["[other]"] * len(comms))
            self.assertEqual(gate.process_summary(705, "node"), "[node]")  # /proc unreadable: ps ucomm
        with mock.patch.object(gate, "LINUX", False):
            self.assertEqual(gate.process_summary(703, "node"), "[node]")

    def test_a_terminal_id_not_shaped_like_one_is_a_question_mark_in_records_and_refusals(self):
        for terminal, kept in (("t5r", "t5r"), ("", ""), ("t5r ACME secret", "?"), ("t5r\udcffACME", "?")):
            with self.subTest(terminal=terminal), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": terminal}):
                self.assertEqual(gate.lease_record("heavy", "app", "npm test")["terminal"], kept)
        self.fake_proc(711, ["node", "x.js"], "node", b"HC_TERMINAL_ID=t5r ACME secret\0")
        self.fake_proc(712, ["node", "y.js"], "node", b"HC_TERMINAL_ID=t5r\xff\xfeACME\0")
        self.fake_proc(713, ["node", "z.js"], "node", b"HC_TERMINAL_ID=t7a\0")
        ps = "  711 95.0 node\n  712 90.0 node\n  713 80.0 node\n"
        with mock.patch.object(gate.subprocess, "check_output", return_value=ps), \
                mock.patch.object(gate, "PROC", self.root / "proc"):
            lines = gate.busiest()
        self.assertEqual([line.split()[3:5] for line in lines], [["terminal", "?"], ["terminal", "?"], ["terminal", "t7a"]])
        self.assertEqual([line for line in lines if "ACME" in line], [])

    def test_a_job_passes_on_only_a_terminal_id_shaped_like_one(self):
        calls = self.fake_systemd()
        for terminal, passed in (("t5r", "t5r"), ("", ""), ("t5r ACME secret", "?"), ("t5r\udcffACME", "?")):
            with self.subTest(terminal=terminal), mock.patch.dict(os.environ, {"HC_TERMINAL_ID": terminal}), \
                    mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()):
                gate.job(argparse.Namespace(name="render", command=["--", "true"], mem=None))
                service = calls.pop()
                self.assertEqual([arg for arg in service[:service.index("--")] if arg.startswith("--setenv")],
                                 [f"--setenv=HC_TERMINAL_ID={passed}"])

    def test_a_scope_file_of_any_shape_never_stops_status_a_refusal_or_a_run(self):
        holder = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        gate.write_json(self.state / "heavy-1.json", {**gate.lease_record("heavy", "app", "npm test", 1), "pid": holder.pid})
        shapes = ("[]", '"x"', "5", "null", '{"cgroup": 5}', '{"cgroup": true}', '{"cgroup": ["a"]}',
                  '{"cgroup": {}}', '{"cgroup": "a\\u0000b"}', "[" * 100000, '{"peak_bytes": "x", "oom_kill": 1}',
                  '{"peak_bytes": [], "oom_kill": 1}')
        scope = self.state / "scopes" / f"{holder.pid}.json"
        scope.parent.mkdir()
        for text in shapes:
            with self.subTest(text=text[:40]):
                scope.write_text(text)
                self.assertIsNone(gate.lease_memory({"pid": holder.pid}))
                with contextlib.redirect_stdout(io.StringIO()), \
                        mock.patch.object(gate.subprocess, "check_output", return_value=""):
                    self.assertEqual(gate.status(argparse.Namespace(json=False)), 0)
                    self.assertEqual(gate.status(argparse.Namespace(json=True)), 0)
                    self.assertIn("heavy-1", gate.refusal("heavy", ["x"], "", self.cfg, gate.QUEUE_AGAIN))
                sidecar = self.state / "scopes/4242.json"
                sidecar.write_text(text)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(gate.finish_run(gate.lease_record("heavy", "app", "npm test"), sidecar, 7,
                                                     time.time(), None), 7)

    def test_a_failing_log_write_of_any_kind_keeps_the_exit_code(self):
        for error in (OSError, TypeError, ValueError, RuntimeError):
            with self.subTest(error=error.__name__), mock.patch.object(gate, "log_peak", side_effect=error("x")):
                sidecar = self.sidecar(peak_bytes=GiB, oom_kill=0)
                self.assertEqual(gate.finish_run(gate.lease_record("heavy", "app", "npm test"), sidecar, 7,
                                                 time.time(), None), 7)

    def test_on_a_mac_the_busiest_processes_are_named_by_their_kernel_name_alone(self):
        """macOS ps's comm is the process title, which a process can set to its arguments; ucomm is the kernel's
        short name. macOS pads the columns, and a name can hold a space."""
        def ps(argv, **_kwargs):
            if "ucomm=" not in argv[-1]:
                return ("  702  95.0 npm run build /Users/x/clients/SECRETCLIENT\n"
                        "  703  60.0 /Applications/Big App.app/Contents/MacOS/SECRETAPP --type=renderer\n")
            return "  702  95.0 npm             \n  703  60,0 Big App         \n  704   1.0 idle    \n  bad line\n\n"

        with mock.patch.object(gate, "LINUX", False), mock.patch.object(gate.subprocess, "check_output", ps):
            lines = gate.busiest()
        self.assertEqual([(line.split()[2], line.split()[-1]) for line in lines], [("702", "[npm]"), ("703", "[other]")])
        self.assertEqual([line for line in lines if "SECRET" in line], [])

    def test_the_run_log_is_readable_only_by_its_owner(self):
        log = self.state / "memory.jsonl"
        gate.log_peak({"summary": "npm test"})
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        log.chmod(0o644)
        gate.log_peak({"summary": "npm test"})
        self.assertEqual((stat.S_IMODE(log.stat().st_mode), len(self.log_entries())), (0o600, 2))

    def test_a_run_refuses_a_command_file_gate_job_did_not_write_and_keeps_it(self):
        ran = self.root / "ran"
        command = json.dumps(["sh", "-c", f"touch {ran}"])
        jobs = self.state / "jobs"
        jobs.mkdir(parents=True)
        outside = self.root / "notes.cmd"
        beside = self.state / "render.abcd1234.cmd"
        linked = jobs / "render.abcd1234.cmd"
        unshaped = jobs / "notes.txt"
        for path in (outside, beside, unshaped):
            path.write_text(command)
        linked.symlink_to(outside)
        for given in (outside, jobs / ".." / beside.name, linked, unshaped):
            with self.subTest(path=given), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.run_gate([], command_file=str(given), pool="job")
        self.assertEqual([path.exists() for path in (outside, beside, linked, unshaped)], [True] * 4)
        self.assertFalse(ran.exists())

    def test_install_makes_the_state_directories_private(self):
        """A host set up by an older gate has 0755 directories; install tightens them."""
        for path in (self.state, self.state / "jobs", self.state / "scopes"):
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(0o755)
        home = self.root / "home"
        with mock.patch.multiple(gate, INSTALLED=home / "gate.py", LINK=home / "bin/gate", HOOK=home / "hook",
                                 UNDO=home / "undo.md", install_slices=lambda: [], config_dirs=lambda: ([], [])), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate.install(argparse.Namespace()), 0)
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (self.state, self.state / "jobs", self.state / "scopes")],
                         [0o700] * 3)

    def test_a_jobs_log_is_readable_only_by_its_owner(self):
        log = self.state / "jobs" / "render.log"
        for _ in range(2):
            with mock.patch.object(gate.shutil, "which", return_value=None), \
                    mock.patch.object(gate.subprocess, "Popen", return_value=mock.Mock(pid=4321)), \
                    mock.patch.object(gate, "held_by_ancestor", return_value=False), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(gate.job(argparse.Namespace(name="render", command=["--", "true"], mem=None)), 0)
            self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
            log.chmod(0o644)  # one created by an older gate

    def test_new_state_directories_are_private(self):
        gate.write_json(self.state / "scopes" / "1.json", {})
        self.assertEqual([stat.S_IMODE(path.stat().st_mode) for path in (self.state, self.state / "scopes")],
                         [0o700, 0o700])


if __name__ == "__main__":
    unittest.main()

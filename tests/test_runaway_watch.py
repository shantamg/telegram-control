import ast
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import random
import re
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "deploy/runaway-watch.py"
UNIT_FILE = ROOT / "deploy/runaway-watch@.service"
SPEC = importlib.util.spec_from_file_location("runaway_watch", SOURCE)
rw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rw)

GB = rw.GB
UID = os.getuid()
USER = f"/user.slice/user-{UID}.slice/user@{UID}.service"
APP = f"{USER}/app.slice/herdr.service"
GATE = f"{USER}/gate.slice"

T0 = 1_800_000_000.0
BOOT = T0 - 1_000_000  # process start ticks (pid*10, 100 Hz) land shortly after boot


def scope(name):
    return f"{GATE}/{name}.scope"


def unit_key(name):
    return "scope:" + scope(name)


class FakeHost:
    """A fake /proc, /sys/fs/cgroup, PSI and meminfo tree on disk, read by the real ProcFS."""

    def __init__(self, root: Path, total_gb=32):
        self.proc, self.cg = root / "proc", root / "cgroup"
        (self.proc / "pressure").mkdir(parents=True)
        self.cg.mkdir()
        (self.proc / "stat").write_text(f"cpu  1 2 3 4\nbtime {int(BOOT)}\n")
        self.disk = root / "disk"
        (self.disk / "out").mkdir(parents=True)
        self.total = int(total_gb * GB)
        self.disk_free = 50 * GB
        self.fs = rw.ProcFS(self.proc, self.cg)
        self.fs.statvfs = lambda _path: SimpleNamespace(f_bavail=self.disk_free // 4096, f_frsize=4096,
                                                        f_blocks=200 * GB // 4096)
        self.memory(self.total // 2)
        self.pressure()
        self.state = {}

    def memory(self, available, swap_free=0):
        (self.proc / "meminfo").write_text(
            f"MemTotal: {self.total // 1024} kB\nMemFree: 0 kB\nMemAvailable: {max(int(available), 0) // 1024} kB\n"
            f"SwapTotal: {swap_free // 1024} kB\nSwapFree: {swap_free // 1024} kB\n")

    def pressure(self, full10=0.0, full60=0.0, io10=0.0, io60=0.0):
        for kind, (a10, a60) in (("memory", (full10, full60)), ("io", (io10, io60))):
            (self.proc / "pressure" / kind).write_text(
                f"some avg10={a10:.2f} avg60={a60:.2f} avg300=0.00 total=0\n"
                f"full avg10={a10:.2f} avg60={a60:.2f} avg300=0.00 total=0\n")

    def add(self, pid, ppid, comm, cmdline, rss=0, uid=UID, env=None, cgroup=APP, start=None, cpu=0, wbytes=0,
            state="S"):
        directory = self.proc / str(pid)
        (directory / "fd").mkdir(parents=True, exist_ok=True)
        env = env or {}
        (directory / "environ").write_bytes(b"".join(f"{k}={v}".encode() + b"\0" for k, v in env.items()))
        (directory / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in cmdline))
        (directory / "cgroup").write_text(f"0::{cgroup}\n")
        if not (directory / "cwd").is_symlink():
            os.symlink(f"/home/ubuntu/work/{comm}", directory / "cwd")
        self.state[pid] = {"ppid": ppid, "comm": comm, "start": start if start is not None else pid * 10, "cpu": cpu,
                           "state": state, "uid": uid, "rss": int(rss), "wbytes": wbytes}
        self._stat(pid)
        self._status(pid)
        self._io(pid)

    def _stat(self, pid):
        s = self.state[pid]
        rest = [s["state"], s["ppid"], *[0] * 9, s["cpu"], 0, *[0] * 6, s["start"], *[0] * 10]
        (self.proc / str(pid) / "stat").write_text(f"{pid} ({s['comm']}) {' '.join(map(str, rest))}\n")

    def _status(self, pid):
        s = self.state[pid]
        (self.proc / str(pid) / "status").write_text(
            f"Name:\t{s['comm']}\nUid:\t{s['uid']}\t{s['uid']}\t{s['uid']}\t{s['uid']}\n"
            f"VmRSS:\t{s['rss'] // 1024} kB\nVmSwap:\t0 kB\n")

    def _io(self, pid):
        (self.proc / str(pid) / "io").write_text(f"rchar: 0\nwchar: 0\nread_bytes: 0\nwrite_bytes: {self.state[pid]['wbytes']}\n")

    def set(self, pid, **changes):
        if "rss" in changes:
            changes["rss"] = int(changes["rss"])
        self.state[pid].update(changes)
        if {"rss", "uid"} & changes.keys():
            self._status(pid)
        if {"start", "cpu", "state", "ppid", "comm"} & changes.keys():
            self._stat(pid)
        if "wbytes" in changes:
            self._io(pid)

    def set_cmdline(self, pid, cmdline):
        (self.proc / str(pid) / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in cmdline))

    def cgroup_memory(self, path, size, file_cache=0):
        directory = self.cg / path.lstrip("/")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "memory.current").write_text(f"{int(size + file_cache)}\n")
        (directory / "memory.stat").write_text(f"anon {int(size)}\nfile {int(file_cache)}\nshmem 0\n")

    def move(self, pid, cgroup):
        (self.proc / str(pid) / "cgroup").write_text(f"0::{cgroup}\n")

    def disk_file(self, pid, fd, name):
        """An open regular file on the pressured filesystem."""
        target = self.disk / "out" / name
        target.write_bytes(b"x")
        os.symlink(str(target), self.proc / str(pid) / "fd" / str(fd))


class Harness:
    """An observer over a FakeHost. Every event goes through the real stdout logger into `lines`."""

    def __init__(self, test, cfg=None, total_gb=32):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.host = FakeHost(root, total_gb)
        self.gate_state = root / "gate-state"
        self.gate_state.mkdir()
        self.lines = []
        self.cfg = {**rw.DEFAULTS, "disk_path": str(self.host.disk), **(cfg or {})}
        self.wd = self.build()
        self.host.add(1, 0, "systemd", ["/sbin/init"], uid=0, cgroup="/init.scope")
        self.host.add(400, 1, "systemd", ["/usr/lib/systemd/systemd", "--user"], cgroup=f"{USER}/init.scope")
        self.host.add(500, 400, "herdr-core", ["herdr-core", "serve"], rss=0.2 * GB)

    def build(self):
        return rw.Observer(self.cfg, self.host.fs, self.emit, gate_state=self.gate_state, pid=99999, history=2000)

    def emit(self, record):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rw.stdout_log(record)
        self.lines.extend(out.getvalue().splitlines())

    def agent(self, pid, terminal, comm="claude", rss=0.6 * GB):
        self.host.add(pid, 500, comm, [comm, "--dangerously-skip-permissions"], rss=rss, env={"HC_TERMINAL_ID": terminal})

    def lease(self, name, pid, terminal, pool="heavy", slot=1, job="run", command="npm test", started=None):
        if started is None:  # written by the holder just after it started
            started = BOOT + self.host.state[pid]["start"] / 100 + 1
        (self.gate_state / f"{name}.json").write_text(json.dumps(
            {"pool": pool, "slot": slot, "pid": pid, "terminal": terminal, "name": job, "command": command,
             "cwd": "/home/ubuntu/work", "started": started}))

    def run(self, start, end, step=30, full_every=30, before=None, full=True):
        t, next_full = start, start
        while t < end:
            if before:
                before(t)
            self.wd.light_tick(t)
            if full and t >= next_full:
                self.wd.full_tick(t)
                next_full += full_every
            self.wd.evaluate(t)
            t += step

    def events(self, kind=None, unit=None):
        return [e for e in self.wd.events if (kind is None or e["event"] == kind) and (unit is None or e.get("unit") == unit)]

    def output(self):
        return "\n".join(self.lines)


# Every fake credential is assembled at runtime, so no literal in this file has a token's shape for push
# protection or a secret scanner to find (test_no_literal_in_this_file_has_a_token_shape checks this file).
LOWER = "abcdefghijklmnopqrstuvwxyz"
UPPER = LOWER.upper()
MIXED = "".join(u + l for u, l in zip(UPPER, LOWER))  # AaBbCc...
FAKE_GITHUB = "gh" + "p_" + LOWER + "0123"
FAKE_HEX = hashlib.sha256(b"fixture").hexdigest()
FAKE_COOKIE = FAKE_HEX[:16]
FAKE_API_KEY = "sek" + "rit-value-1"
FAKE_STRIPE_SECRET = "s" + "k_" + "live_" + LOWER[:12] + "4321"
FAKE_DIGITLESS = MIXED[:34]
FAKE_JWT = ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=")
                    for part in (b'{"alg":"HS256"}', b'{"sub":"x"}', b"BaselineSecretValueAbcdef"))
PW = "hunter" + "2"


class CommandSummaryTest(unittest.TestCase):
    """A command is logged as a summary: the program, for an interpreter or runner its script, module or
    subcommand, the names of options, and how many other arguments there were. Never an argument's value."""

    SUMMARIES = [
        (["node", "/home/ubuntu/w/node_modules/.bin/jest", "--runInBand", "a", "b", "c"], "node jest --runInBand (+3 args)"),
        (["/usr/bin/python3.11", "-u", "/srv/app/train.py", "--epochs", "3"], "python3.11 -u train.py --epochs (+1 arg)"),
        (["python3", "-m", "pytest", "-x", "tests/unit"], "python3 -m pytest -x (+1 arg)"),
        (["python3", "-c", "import os; print(1)"], "python3 -c (+1 arg)"),
        (["node", "--max-old-space-size=4096", "jest"], "node --max-old-space-size jest"),
        (["node", "-r", "dotenv/config", "app.js"], "node -r (+2 args)"),
        (["/bin/bash", "-lc", "PORT=1 npm test"], "bash -lc npm (+1 arg)"),
        (["sh", "deploy/run.sh", "--fast"], "sh run.sh --fast"),
        (["npx", "tsc", "--noEmit", "-p", "tsconfig.json"], "npx tsc --noEmit -p (+1 arg)"),
        (["pnpm", "exec", "vitest", "run"], "pnpm exec vitest (+1 arg)"),
        (["yarn", "dlx", "create-thing", "app"], "yarn dlx create-thing (+1 arg)"),
        (["npm", "run", "dev"], "npm run dev"),
        (["uv", "run", "pytest", "-q"], "uv run pytest -q"),
        (["deno", "run", "--allow-net", "server.ts"], "deno run --allow-net (+1 arg)"),
        (["blender", "-b", "/home/ubuntu/renders/scene.blend", "-a"], "blender -b -a (+1 arg)"),
        (["mysql", "-uroot", "-p" + PW, "app"], "mysql -u -p (+1 arg)"),
        (["tool", "--client-secret", "--looks-like-a-flag value"], "tool --client-secret (+1 arg)"),
    ]

    def test_a_summary_names_the_program_script_and_options(self):
        for argv, expected in self.SUMMARIES:
            with self.subTest(argv=argv):
                self.assertEqual(rw.P(comm=argv[0][:15], cmdline=tuple(argv)).command(), expected)
        title = rw.P(comm="postgres", cmdline=("postgres: app app 127.0.0.1(5555) idle",))
        self.assertEqual(title.command(), "postgres")
        self.assertEqual(rw.P(comm="kthreadd", cmdline=()).command(), "[kthreadd]")

    def test_a_process_without_a_command_line_shows_its_name_only_if_plain(self):
        """comm is settable by the process itself (prctl), so it passes the same name check as a program."""
        for comm in ("kworker/0:1", "x " + PW, "a=" + PW, "~/.ssh"):
            with self.subTest(comm=comm):
                self.assertEqual(rw.P(comm=comm, cmdline=()).command(), "[?]")

    def test_a_shell_string_names_its_command_only_after_plain_assignments(self):
        phrase = "correct horse battery staple"
        hidden = [
            f"PASSPHRASE='{phrase}' gpg -d f",
            'MSG="deploy token abc123 expires" ./run',
            "A='a b c' cmd",
            "KEY=$SECRET_FROM_ENV tool",
            "KEY=`cat key` tool",
            "KEY=a\\ b tool",
            "'gpg' -d f",
            'KEY="" tool',
        ]
        for code in hidden:
            with self.subTest(code=code):
                self.assertEqual(rw.P(comm="bash", cmdline=("bash", "-c", code)).command(), "bash -c (+1 arg)")
        named = {"PORT=1 HOST=db.local:5432 URL=https://a/b@c,%+- npm test": "npm", "EMPTY= make": "make",
                 "cd /srv/app && make": "cd"}
        for code, command in named.items():
            with self.subTest(code=code):
                self.assertEqual(rw.P(comm="bash", cmdline=("bash", "-c", code)).command(), f"bash -c {command} (+1 arg)")

    def test_a_flag_between_the_code_option_and_the_code_does_not_unhide_it(self):
        cases = [
            (["bash", "-c", "-l", "curl https://user:pass@host/api/TOKEN123"], "bash -c -l curl (+1 arg)"),
            (["bash", "-c", "-e", "-x", "curl -u admin:SECRET https://x"], "bash -c -e -x curl (+1 arg)"),
            (["perl", "-pe", "SECRETCODE", "file"], "perl -p (+2 args)"),
            (["perl", "-ne", "print if m/x/SECRET"], "perl -n (+1 arg)"),
            (["ruby", "-ne", "SECRET"], "ruby -n (+1 arg)"),
            (["python3", "-c", "-u", "x/SECRET"], "python3 -c (+2 args)"),  # python's code is "-u"
            (["python3", "-m", "-u", "pytest"], "python3 -m -u pytest"),
            (["python3", "-uc", "x/SECRET"], "python3 -uc (+1 arg)"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                summary = rw.P(comm=argv[0], cmdline=tuple(argv)).command()
                self.assertEqual(summary, expected)
                self.assertNotIn("SECRET", summary)
                self.assertNotIn("TOKEN", summary)

    def test_a_long_option_or_double_dash_before_the_code_does_not_unhide_it(self):
        cases = [
            (["bash", "-c", "--norc=1", "curl https://h/api/TOKEN123"], "bash -c --norc (+1 arg)"),
            (["bash", "-c", "--", "x/SECRETZ"], "bash -c (+1 arg)"),
            (["bash", "-c", "-Z", "v", "curl https://h/api/TOKEN123"], "bash -c -Z (+2 args)"),
            (["perl", "-e", "--x=y", "SECRETX"], "perl -e (+2 args)"),
            (["python3", "-c", "--x=1", "a/SECRETY"], "python3 -c (+2 args)"),
            (["node", "-e", "--", "a/SECRETN"], "node -e (+2 args)"),
            (["ruby", "-e", "-x", "a/SECRETR"], "ruby -e (+2 args)"),
            (["node", "--eval", "--x", "a/SECRETE"], "node --eval (+2 args)"),
            (["python3", "-m", "--", "a/SECRETM"], "python3 -m (+1 arg)"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                summary = rw.P(comm=argv[0], cmdline=tuple(argv)).command()
                self.assertNotIn("SECRET", summary)
                self.assertNotIn("TOKEN", summary)
                self.assertEqual(summary, expected)

    def test_a_shell_reading_its_script_from_stdin_names_no_argument(self):
        """`sh -s` takes its script from stdin, so every argument after it, even past `--`, is the script's."""
        cases = [
            (["bash", "-s", "--", "SECRETARG"], "bash -s (+1 arg)"),
            (["zsh", "-s", "--", "SECRETARG"], "zsh -s (+1 arg)"),
            (["sh", "-s", "--", "--token", "SECRETX"], "sh -s (+2 args)"),
            (["bash", "-xs", "SECRETARG"], "bash -xs (+1 arg)"),
            (["dash", "-s", "SECRETARG"], "dash -s (+1 arg)"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                summary = rw.P(comm=argv[0], cmdline=tuple(argv)).command()
                self.assertNotIn("SECRET", summary)
                self.assertNotIn("token", summary)
                self.assertEqual(summary, expected)

    def test_a_shell_string_names_nothing_unless_its_first_word_is_plain(self):
        hidden = [
            "DIR=~/clients/ACMECORP make",
            "API=https://h/v1?next=/SECRETPATH run",
            "A=1;B=tok/SECRETTAIL cmd",
            ">/var/tmp/SECRETFILE prog",
            "2>/x/SECRETLOG prog",
            "K+=/x/SECRETV prog",
            "arr[0]=/x/SECRETV prog",
            "~/ACMECORP/bin/tool",
            "a?b/SECRETQ x",
        ]
        for code in hidden:
            for argv in (["sh", "-c", code], ["bash", "-lc", code]):
                with self.subTest(argv=argv):
                    summary = rw.P(comm=argv[0], cmdline=tuple(argv)).command()
                    self.assertNotIn("SECRET", summary)
                    self.assertNotIn("ACMECORP", summary)
                    self.assertEqual(summary, f"{argv[0]} {argv[1]} (+1 arg)")
        self.assertEqual(rw.P(comm="sh", cmdline=("sh", "-c", "A=/x/y ./bin/make-it all")).command(), "sh -c make-it (+1 arg)")

    def test_a_runner_names_at_most_one_verb_and_its_target(self):
        cases = [
            (["npm", "run", "task", "SECRETARG"], "npm run task (+1 arg)"),
            (["pnpm", "exec", "task", "SECRETX"], "pnpm exec task (+1 arg)"),
            (["uv", "run", "run", "SECRETX"], "uv run run (+1 arg)"),
            (["yarn", "run", "exec", "x", "SECRETX"], "yarn run exec (+2 args)"),
            (["bun", "x", "run", "SECRETX"], "bun x run (+1 arg)"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                summary = rw.P(comm=argv[0], cmdline=tuple(argv)).command()
                self.assertNotIn("SECRET", summary)
                self.assertEqual(summary, expected)

    def test_after_the_script_a_short_option_shows_only_its_first_letter(self):
        cases = [
            (["bash", "deploy.sh", "-p" + PW], "bash deploy.sh -p"),
            (["bash", "sign.sh", "-kbeef1234cafe"], "bash sign.sh -k"),
            (["python3", "tool.py", "-sSECRET"], "python3 tool.py -s"),
            (["python3", "-c", "pass", "-sSECRET"], "python3 -c -s (+1 arg)"),
            (["bash", "-" + "e" * 3000], "bash -eeee"),
            (["bash", "-euxo", "pipefail", "x.sh"], "bash -euxo (+2 args)"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=" ".join(argv)[:40]):
                self.assertEqual(rw.P(comm=argv[0], cmdline=tuple(argv)).command(), expected)

    def test_no_argument_value_reaches_a_summary(self):
        secrets = [PW, FAKE_GITHUB, FAKE_API_KEY, FAKE_HEX, FAKE_DIGITLESS, FAKE_JWT, FAKE_STRIPE_SECRET]
        for secret in secrets:
            forms = [
                ["tool", secret], ["tool", "--key", secret], ["tool", "-k", secret], ["tool", "-p" + secret],
                ["tool", "--opaque=" + secret], ["curl", "-u", "admin:" + secret, "https://x"],
                ["node", "app.js", secret], ["node", "--inspect", secret, "app.js"],
                ["python3", "-W", secret, "x.py"], ["python3", "-c", "print('" + secret + "')"],
                ["bash", "-s", secret], ["bash", "-c", "curl -u admin:" + secret + " https://x"],
                ["bash", "-c", "TOKEN=" + secret + " node x.js"], ["npm", "--_authToken", secret, "publish"],
                ["npx", "--registry", secret, "pkg"], ["env", "API_TOKEN=" + secret, "node", "x.js"],
                ["psql", "postgres://admin:" + secret + "@db/app"], ["redis-cli", "-a", secret, "ping"],
            ]
            for argv in forms:
                with self.subTest(argv=argv):
                    self.assertNotIn(secret[:6], rw.P(comm=argv[0], cmdline=tuple(argv)).command())

    def test_only_the_first_4_kb_of_a_command_line_is_read(self):
        h = Harness(self)
        h.host.add(700, 500, "node", ["node", "x.js"] + ["a" * 1000] * 100)
        argv = h.host.fs.cmdline(700)
        self.assertEqual(argv[:2], ("node", "x.js"))
        self.assertEqual(len("\0".join(argv)), 4096)

    def test_labels_are_built_only_for_logged_events(self):
        h = Harness(self)
        h.agent(1000, "t1")
        for pid in range(1100, 1160):
            h.host.add(pid, 1000, "node", ["node", "worker.js", "--id", str(pid)], rss=0.01 * GB)
        calls = []
        real = rw.summarize
        rw.summarize = lambda argv, comm: calls.append(argv) or real(argv, comm)
        self.addCleanup(setattr, rw, "summarize", real)
        h.run(T0, T0 + 600)
        self.assertEqual(list(h.wd.events), [])
        self.assertEqual(calls, [])


class PathTest(unittest.TestCase):
    """A path is logged as its last component: the unit's cwd, a gate scope, a job's log, open directories."""

    def test_paths_are_logged_by_their_last_component(self):
        h, before = runaway(self)
        (h.host.proc / "2001/cwd").unlink()
        os.symlink("/home/ubuntu/clients/acme-merger/render", h.host.proc / "2001/cwd")
        h.host.disk_file(2001, 8, "big.bin")
        os.symlink("/dev/shm/chrome-blob (deleted)", h.host.proc / "2001/fd/7")

        def writing(t):
            before(t)
            h.host.set(2001, wbytes=int((t - T0) * 40 * 2 ** 20))
            h.host.disk_free = 2 * GB
        h.run(T0, T0 + 3600, before=writing)
        events = {e["event"]: e for e in h.events()}
        notice = events["notice"]
        self.assertEqual((notice["unit"], notice["cwd"], notice["log"]), ("run-r2001.scope", "render", "render.log"))
        disk = events["disk-critical"]
        self.assertEqual(disk["writers"][0]["unit"], "run-r2001.scope")
        self.assertEqual(sorted(disk["open_directories"]), ["out (1)", "shm (deleted files) (1)"])
        for path in ("/home/ubuntu", "acme-merger", "gate.slice", "user.slice", str(h.gate_state), str(h.host.disk / "out")):
            self.assertNotIn(path, h.output())


class CostTest(unittest.TestCase):
    """Every string an agent controls, at 4 KB in a pathological shape, costs about 8 times what it costs at 512
    bytes: linear. A pattern that backtracks quadratically costs 64 times as much and fails."""

    SHAPES = {"tokentoken.": "tokentoken.", "--a": "--a", "a.": "a.", "a-": "a-", "a/": "a/", "mixed": MIXED}

    def calls(self, text):
        h = self.h
        root = rw.P(pid=4242, ppid=1, comm="node", uid=UID, cmdline=("node", text))
        cgroup = f"{GATE}/{text}.scope"
        unit = rw.Unit("scope:" + cgroup, "scope", cgroup, 10)
        unit.root, unit.members = root, [root.pid]

        def fields():
            h.wd.fs.cwd = lambda pid: "/" + text
            return h.wd.unit_fields(unit, T0)

        def directories():
            h.wd.fs.fd_targets = lambda pid: ["/" + text + "/f", "/" + text + "/g (deleted)"]
            return h.wd.directories(unit)
        pieces = [text[i:i + 4] for i in range(0, len(text), 4)]
        return {"argument": root.command,
                "bash -c": rw.P(comm="bash", cmdline=("bash", "-c", text)).command,
                "many arguments": rw.P(comm="node", cmdline=("node", *pieces)).command,
                "unit fields": fields, "open directories": directories}

    def test_a_4_kb_pathological_input_costs_linear_time(self):
        self.h = Harness(self)
        self.h.wd.light_tick(T0)

        def fastest(call, tries, bound=0.0):
            best = math.inf
            for _ in range(tries):
                start = time.perf_counter()
                call()
                best = min(best, time.perf_counter() - start)
                if best < bound:
                    break
            return best

        worst = 0.0
        for name, piece in self.SHAPES.items():
            small = self.calls(piece * (500 // len(piece)))
            big = self.calls(piece * (4000 // len(piece)))
            for form in big:
                with self.subTest(shape=name, form=form):
                    bound = 16 * fastest(small[form], 5) + 0.002
                    cost = fastest(big[form], 3, bound)
                    worst = max(worst, cost)
                    self.assertLess(cost, bound)
        print(f"\nslowest 4 KB input: {worst * 1000:.2f} ms")


class EnvironTest(unittest.TestCase):
    def test_only_the_terminal_id_is_kept(self):
        h = Harness(self)
        h.host.add(700, 500, "node", ["node", "server.js"], rss=0.3 * GB,
                   env={"SECRET_TOKEN": PW, "HC_TERMINAL_ID": "t7", "DATABASE_URL": "postgres://u:pw@x/db"})
        self.assertEqual(h.host.fs.terminal(700), "t7")
        h.wd.light_tick(T0)
        h.wd.full_tick(T0)
        h.wd.evaluate(T0)
        dump = json.dumps([h.lines, list(h.wd.events), [p.terminal for p in h.wd.procs.values()],
                           list(h.host.fs.cache.values())], default=str)
        self.assertNotIn(PW, dump)
        self.assertNotIn("DATABASE_URL", dump)
        self.assertEqual(h.wd.procs[700].terminal, "t7")

    def test_a_terminal_id_that_could_be_an_option_is_dropped(self):
        self.assertEqual(rw.terminal_from_environ(b"A=1\0HC_TERMINAL_ID=--force\0"), "")
        self.assertEqual(rw.terminal_from_environ(b"HC_TERMINAL_ID=t3\0B=2\0"), "t3")


def gated_jest(h):
    """Agent tAgent's gate run (holder 3000) of a 1 GB jest in scope run-r3001 whose own environment says tEnv."""
    h.agent(2900, "tAgent")
    h.host.add(2905, 2900, "bash", ["/bin/bash"])
    h.host.add(3000, 2905, "python3", ["python3", "/x/resource-gate.py", "run", "x"])
    h.host.add(3001, 3000, "node", ["node", "jest"], rss=GB, cgroup=scope("run-r3001"), env={"HC_TERMINAL_ID": "tEnv"})
    return BOOT + h.host.state[3000]["start"] / 100


class AttributionTest(unittest.TestCase):
    def test_order_lease_then_environ_then_agent_then_unowned(self):
        h = Harness(self)
        h.agent(2900, "tAgent")
        h.host.add(2905, 2900, "bash", ["/bin/bash", "-c", "gate run npm test"], env={"HC_TERMINAL_ID": "tAgent"})
        h.host.add(3000, 2905, "python3", ["python3", "/x/resource-gate.py", "run", "npm test"], env={"HC_TERMINAL_ID": "tAgent"})
        h.host.add(3001, 3000, "node", ["node", "jest"], rss=1 * GB, cgroup=scope("run-r3001"), env={"HC_TERMINAL_ID": "tEnv"})
        h.lease("heavy-1", 3000, "tLease")
        # A scope whose lease names no terminal falls through to the process's own environment.
        h.host.add(3010, 2905, "python3", ["python3", "/x/resource-gate.py", "run", "x"])
        h.host.add(3011, 3010, "node", ["node", "vitest"], rss=0.5 * GB, cgroup=scope("run-r3011"), env={"HC_TERMINAL_ID": "tEnv2"})
        h.lease("heavy-2", 3010, "", slot=2)
        h.host.add(3100, 2900, "bash", ["/bin/bash", "-c", "npm run dev"])
        h.host.add(3101, 3100, "node", ["node", "dev.js"], rss=1 * GB, env={"HC_TERMINAL_ID": "tOwn"})
        h.host.add(3200, 2900, "bash", ["/bin/bash", "-c", "npx jest"])
        h.host.add(3201, 3200, "node", ["node", "jest"], rss=0.5 * GB)
        for worker in (3202, 3203, 3204):
            h.host.add(worker, 3201, "node", ["node", "jest-worker"], rss=0.7 * GB)
        h.host.add(3301, 400, "node", ["node", "orphan.js"], rss=0.4 * GB)
        h.wd.light_tick(T0)
        h.wd.full_tick(T0)
        by_pid = {u.root.pid: u for u in h.wd.units.values()}
        self.assertEqual((by_pid[3001].owner["terminal"], by_pid[3001].owner["via"]), ("tLease", "gate lease"))
        self.assertEqual(by_pid[3001].kind, "scope")
        self.assertEqual((by_pid[3011].owner["terminal"], by_pid[3011].owner["via"]), ("tEnv2", "its environment"))
        self.assertEqual(by_pid[3011].owner["lease"]["pool"], "heavy")
        self.assertEqual(by_pid[3100].owner["terminal"], "tAgent")  # the dev server's root is the agent's shell
        self.assertEqual(h.wd.attribute(3101, h.wd.read_leases())["via"], "its environment")
        self.assertEqual(h.wd.attribute(3101, {})["terminal"], "tOwn")
        self.assertEqual((by_pid[3200].owner["terminal"], by_pid[3200].owner["via"]), ("tAgent", "agent ancestor claude pid 2900"))
        self.assertEqual(sorted(by_pid[3200].members), [3200, 3201, 3202, 3203, 3204])  # one test run, many workers
        self.assertAlmostEqual(by_pid[3200].size / GB, 0.5 + 3 * 0.7, places=3)
        self.assertEqual(by_pid[3301].owner["terminal"], "")
        self.assertTrue(by_pid[3301].owner["via"].startswith("unowned"))

    def test_scope_size_excludes_page_cache(self):
        h = Harness(self)
        h.host.add(3001, 500, "blender", ["blender", "-b", "x.blend"], rss=5 * GB, cgroup=scope("run-r3001"))
        h.host.cgroup_memory(scope("run-r3001"), 2 * GB, file_cache=6 * GB)
        h.wd.light_tick(T0)
        h.wd.full_tick(T0)
        self.assertEqual(h.wd.units[unit_key("run-r3001")].size, 2 * GB)

    def test_a_lease_whose_holder_pid_was_recycled_is_not_trusted(self):
        h = Harness(self)
        holder_start = gated_jest(h)
        h.lease("heavy-1", 3000, "tLease", started=holder_start - 3600)  # written before this process existed
        h.lease("heavy-2", 3000, "tOld", started=BOOT - 3600)  # from before the last boot
        h.wd.light_tick(T0)
        h.wd.full_tick(T0)
        unit = h.wd.units[unit_key("run-r3001")]
        self.assertEqual((unit.owner["terminal"], unit.owner["via"]), ("tEnv", "its environment"))

    def test_a_lease_is_trusted_only_if_written_at_most_one_second_before_its_holder_started(self):
        for offset, owner in ((-1.5, "tEnv"), (-0.5, "tLease")):
            with self.subTest(offset=offset):
                h = Harness(self)
                holder_start = gated_jest(h)
                h.lease("heavy-1", 3000, "tLease", started=holder_start + offset)
                h.wd.light_tick(T0)
                h.wd.full_tick(T0)
                self.assertEqual(h.wd.units[unit_key("run-r3001")].owner["terminal"], owner)

    def test_state_files_that_would_stall_or_crash_are_skipped(self):
        h = Harness(self)
        gated_jest(h)
        os.mkfifo(h.gate_state / "stall.json")
        outside = Path(h.dir.name) / "outside.json"
        outside.write_text(json.dumps({"pid": 3000, "terminal": "tLink", "started": T0}))
        os.symlink(outside, h.gate_state / "link.json")
        (h.gate_state / "big.json").write_text(json.dumps({"pid": 3000, "terminal": "tBig", "started": T0,
                                                           "pad": "x" * 100000}))
        for name, started in (("digits", "1" * 400), ("nan", "NaN"), ("bool", "true"), ("text", '"5"'),
                              ("huge", "1e400")):
            (h.gate_state / f"{name}.json").write_text(f'{{"pid": 3000, "terminal": "t{name}", "started": {started}}}')
        owners = []

        def work():
            h.wd = h.build()
            h.wd.light_tick(T0)
            h.wd.full_tick(T0)
            owners.append(h.wd.units[unit_key("run-r3001")].owner)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        thread.join(10)
        self.assertTrue(owners, "stalled on a FIFO")
        self.assertEqual(owners[0]["terminal"], "tEnv")


def leaky(h, pid, terminal, gb_per_hour, start_gb, t_start, cgroup=None, cmd=("blender", "-b", "scene.blend")):
    """Register a process (in a gate scope when `cgroup`) whose memory grows linearly; returns an updater."""
    h.host.add(pid, 500 if cgroup is None else pid - 1, cmd[0], list(cmd), rss=start_gb * GB, cgroup=cgroup or APP,
               env={"HC_TERMINAL_ID": terminal})

    def update(t):
        size = (start_gb + gb_per_hour * max(t - t_start, 0) / 3600) * GB
        h.host.set(pid, rss=size)
        if cgroup:
            h.host.cgroup_memory(cgroup, size)
    update(t_start)
    return update


def runaway(test, cfg=None, cmd=("blender", "-b", "scene.blend")):
    """A 6 GB/h scope leak (pid 2001, owner t1, gate job `render`) that becomes a STOP-level runaway ~50 min in."""
    h = Harness(test, cfg)
    h.agent(1000, "t1")
    h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "gate job render"])
    h.host.add(2000, 1005, "python3", ["python3", "/x/resource-gate.py", "run", "--pool", "job", "--name", "render"])
    h.lease("job-1", 2000, "t1", pool="job", job="render", command="blender -b scene.blend")
    update = leaky(h, 2001, "t1", 6.0, 4.0, T0, cgroup=scope("run-r2001"), cmd=cmd)

    def before(t):
        update(t)
        h.host.memory(h.host.total - 22 * GB - h.host.state[2001]["rss"])
    return h, before


class GrowthTest(unittest.TestCase):
    def test_steady_tsc_postgres_and_dev_server_are_never_flagged(self):
        h = Harness(self)
        h.agent(1100, "t2")
        h.host.add(1105, 1100, "bash", ["/bin/bash", "-c", "gate run 'npx tsc'"])
        h.host.add(1110, 1105, "python3", ["python3", "/x/resource-gate.py", "run", "npx tsc"])
        h.host.add(1111, 1110, "node", ["node", "tsc", "--noEmit"], rss=2.4 * GB, cgroup=scope("run-r1111"))
        h.lease("heavy-1", 1110, "t2", command="npx tsc --noEmit")
        h.host.add(200, 1, "postgres", ["/usr/lib/postgresql/16/bin/postgres", "-D", "/var/lib/postgresql"],
                   rss=1.3 * GB, uid=113, cgroup="/system.slice/postgresql@16-main.service")
        h.host.add(1311, 500, "node", ["node", "ts-node", "src/server.ts"], rss=3 * GB, env={"HC_TERMINAL_ID": "t4"})
        noise = random.Random(7)
        h.host.memory(4 * GB)  # tight but steady

        def before(t):
            h.host.cgroup_memory(scope("run-r1111"), (2.4 + noise.uniform(-0.05, 0.05)) * GB)
            h.host.set(1311, rss=(3 + noise.uniform(-0.05, 0.05)) * GB)
            h.host.set(200, rss=(1.3 + noise.uniform(-0.02, 0.02)) * GB)
        h.run(T0, T0 + 3 * 3600, before=before)
        self.assertEqual(list(h.wd.events), [])
        self.assertEqual(h.lines, [])
        self.assertTrue(all(u.growth is None for u in h.wd.units.values()))

    def test_a_steady_leak_is_noticed_once_it_is_ten_percent_of_ram_with_an_hour_of_fit(self):
        h = Harness(self)
        h.agent(1000, "t1")
        update = leaky(h, 1500, "t1", 1.4, 1.0, T0)
        h.run(T0, T0 + 3 * 3600, before=update)
        notices = h.events("notice")
        # 3.2 GB (10% of 32 GB) is reached after 1.57 h; the fit has had its hour by then.
        self.assertAlmostEqual((notices[0]["t"] - T0) / 3600, 2.2 / 1.4, delta=0.02)
        self.assertEqual(notices[0]["owner"], "t1")
        self.assertEqual(notices[0]["leak_fit"]["window_min"], 60)
        self.assertAlmostEqual(notices[0]["leak_fit"]["slope_gb_h"], 1.4, delta=0.05)
        # Repeated at most once per event_repeat_min (30 min) while it lasts.
        gaps = [b["t"] - a["t"] for a, b in zip(notices, notices[1:])]
        self.assertTrue(gaps)
        self.assertTrue(all(gap >= 1800 for gap in gaps), gaps)
        self.assertEqual(len(h.lines), len(h.wd.events))

    def test_a_tree_units_size_carries_the_shared_page_caveat(self):
        """S1-9: smaps_rollup PSS is not cheap to read every 30 s, so the log says RSS double-counts shared pages."""
        h = Harness(self)
        h.agent(1000, "t1")
        update = leaky(h, 1500, "t1", 1.4, 3.0, T0)
        h.run(T0, T0 + 3600 + 120, before=update)
        notice = h.events("notice")[0]
        self.assertEqual(notice["unit_kind"], "tree")
        self.assertIn("counted more than once", notice["size_basis"])
        self.assertNotIn("smaps", SOURCE.read_text())

    def test_process_growth_is_keyed_by_pid_and_start_time(self):
        h, before = runaway(self)
        h.run(T0, T0 + 1800, before=before)
        h.host.set(2001, start=777777)  # same pid, new process: its growth history starts over
        h.wd.full_tick(T0 + 1800)
        unit = h.wd.units[unit_key("run-r2001")]
        self.assertEqual(h.wd.process_growth(h.wd.procs[2001], unit, 600), 0)

    def test_growth_history_restarts_whenever_a_live_pid_changes_unit(self):
        h, before = runaway(self)
        h.run(T0, T0 + 1800, before=before)
        first = h.wd.units[unit_key("run-r2001")]
        self.assertGreater(h.wd.process_growth(h.wd.procs[2001], first, 600), 0.5 * GB)
        h.host.move(2001, scope("run-r2002"))  # carries its 7 GB into another scope
        h.run(T0 + 1800, T0 + 1900, before=before)
        moved = h.wd.units[unit_key("run-r2002")]
        self.assertLess(h.wd.process_growth(h.wd.procs[2001], moved, 600), 0.2 * GB)  # only growth since the move
        h.host.move(2001, scope("run-r2001"))  # and back: the old baseline is gone too
        h.wd.full_tick(T0 + 1900)
        back = h.wd.units[unit_key("run-r2001")]
        self.assertEqual(h.wd.process_growth(h.wd.procs[2001], back, 600), 0)


class HostPressureTest(unittest.TestCase):
    def test_pressure_without_a_runaway_logs_the_host_and_names_no_target(self):
        h = Harness(self)
        for pid, terminal in ((1000, "t1"), (1100, "t2"), (1200, "t3")):
            h.agent(pid, terminal)
            h.host.add(pid + 5, pid, "bash", ["/bin/bash", "-c", "gate run npm test"])
            h.host.add(pid + 10, pid + 5, "python3", ["python3", "/x/resource-gate.py", "run", "npm test"])
            h.host.add(pid + 11, pid + 10, "node", ["node", "jest"], rss=3 * GB, cgroup=scope(f"run-r{pid + 11}"))
            h.host.cgroup_memory(scope(f"run-r{pid + 11}"), 3 * GB)
            h.lease(f"heavy-{pid}", pid + 10, terminal)
        h.host.memory(1 * GB)  # 3% of RAM: STOP level
        h.host.pressure(full10=45, full60=25)
        h.run(T0, T0 + 600, step=5)
        self.assertEqual(h.events("would-stop"), [])
        critical = h.events("host-critical")
        self.assertEqual(len(critical), 1)  # once per 30 min, not every 5 s
        self.assertTrue(any("under 5% of RAM" in reason for reason in critical[0]["reasons"]))
        self.assertEqual(sorted(row["pid"] for row in critical[0]["units"] if row["command"] == "node jest"),
                         [1011, 1111, 1211])


class WouldStopTest(unittest.TestCase):
    def test_a_runaway_is_logged_as_would_stop_naming_one_process(self):
        h, before = runaway(self)
        jobs = h.gate_state / "jobs"
        jobs.mkdir()
        (jobs / "render.log").write_text("\n".join([f"frame {i} done" for i in range(30)]
                                                   + [f"export API_TOKEN={FAKE_COOKIE} # oops"]) + "\n")
        h.run(T0, T0 + 3600, before=before)
        stops = h.events("would-stop")
        self.assertEqual(len(stops), 1)  # once per unit per 30 min
        stop = stops[0]
        self.assertEqual(stop["target"]["pid"], 2001)
        self.assertEqual(stop["target"]["command"], "blender -b (+1 arg)")
        self.assertEqual((stop["rank"], stop["of"]), (1, 1))
        self.assertEqual(stop["owner"], "t1")
        self.assertEqual(stop["lease"]["name"], "render")
        self.assertEqual(stop["log"], "render.log")  # the name, never the contents
        self.assertNotIn("frame", h.output())
        self.assertNotIn(FAKE_COOKIE, h.output())

    def test_every_would_stop_candidate_is_logged_in_order_of_evidence(self):
        """S1-10: all candidates in the tick, not just the first."""
        h, before = runaway(self)
        h.agent(1100, "t2")
        h.host.add(3000, 1100, "python3", ["python3", "/x/resource-gate.py", "run", "x"])
        second = leaky(h, 3001, "t2", 3.0, 4.0, T0, cgroup=scope("run-r3001"), cmd=("python3", "train.py"))

        def both(t):
            before(t)
            second(t)
            h.host.memory(h.host.total - 18 * GB - h.host.state[2001]["rss"] - h.host.state[3001]["rss"])
        h.run(T0, T0 + 3600, step=5, before=both)
        stops = h.events("would-stop")
        first = [e for e in stops if e["t"] == stops[0]["t"]]
        self.assertEqual([(e["rank"], e["of"], e["target"]["pid"]) for e in first], [(1, 2, 2001), (2, 2, 3001)])

    def test_agents_their_shells_and_protected_names_are_never_named(self):
        h = Harness(self, {"protected": ["important-daemon"]})
        h.agent(1000, "t1")
        h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "python3 leak.py"])
        h.host.add(1006, 1005, "python3", ["python3", "leak.py"], rss=1 * GB)
        growers = {
            1000: lambda t: h.host.set(1000, rss=(1 + 3 * (t - T0) / 3600) * GB),        # the agent itself
            1005: lambda t: h.host.set(1005, rss=(0.1 + 3 * (t - T0) / 3600) * GB),      # its shell
            1006: lambda t: h.host.set(1006, rss=(1 + 6 * (t - T0) / 3600) * GB),        # the real leaf
        }
        h.host.add(1500, 500, "important-daemon", ["important-daemon"], rss=6 * GB, env={"HC_TERMINAL_ID": "t9"})
        growers[1500] = lambda t: h.host.set(1500, rss=(6 + 6 * (t - T0) / 3600) * GB)

        def before(t):
            for grow in growers.values():
                grow(t)
            h.host.memory(0.04 * h.host.total)
        h.run(T0, T0 + 1800, step=10, before=before)
        stops = h.events("would-stop")
        self.assertEqual({e["target"]["pid"] for e in stops if "target" in e}, {1006})
        self.assertTrue(any(e.get("no_target", "").startswith("everything in it is protected") for e in stops))
        for pid in (1000, 1005, 1500, 500, 400):
            self.assertIsNotNone(h.wd.protected(h.wd.procs[pid]), pid)

    def test_postgres_and_other_users_are_protected(self):
        h = Harness(self)
        pg = rw.P(pid=200, ppid=1, comm="postgres", uid=UID, cmdline=("/usr/lib/postgresql/16/bin/postgres",))
        other = rw.P(pid=300, ppid=1, comm="node", uid=UID + 1, cmdline=("node",))
        backend = rw.P(pid=201, ppid=200, comm="postgres", uid=UID, cmdline=("postgres: app app 127.0.0.1(5555) idle",))
        for p in (pg, other, backend):
            self.assertIsNotNone(h.wd.protected(p))

    def test_a_target_must_explain_the_units_growth(self):
        h = Harness(self, {"protected": ["important-daemon"]})
        h.agent(1000, "t1")
        h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "python3 runner.py"])
        h.host.add(1006, 1005, "python3", ["python3", "runner.py"], rss=0.5 * GB)
        h.host.add(1007, 1006, "important-daemon", ["important-daemon"], rss=6 * GB)

        def before(t):
            h.host.set(1007, rss=(6 + 6 * (t - T0) / 3600) * GB)
            h.host.memory(0.04 * h.host.total)
        h.run(T0, T0 + 1800, step=10, before=before)
        stops = h.events("would-stop")
        self.assertTrue(stops)
        self.assertFalse(any("target" in e for e in stops))
        self.assertIn("no stoppable process explains its growth", stops[0]["no_target"])

    def test_a_startup_ramp_never_outranks_a_steady_leak(self):
        h = Harness(self)
        h.agent(1000, "t1")
        h.agent(1100, "t2")
        blender = leaky(h, 2001, "t1", 1.4, 6.0, T0 - 3 * 3600, cgroup=scope("run-r2001"))
        h.host.add(1110, 1100, "python3", ["python3", "/x/resource-gate.py", "run", "npm test"])
        ramp_start = T0 + 3600

        def before(t):
            blender(t)
            if t >= ramp_start and 1111 not in h.host.state:
                h.host.add(1111, 1110, "node", ["node", "jest"], cgroup=scope("run-r1111"))
            ramp = 3.0 * min(max(t - ramp_start, 0) / 300, 1.0) if t >= ramp_start else 0.0
            if t >= ramp_start:
                h.host.set(1111, rss=ramp * GB)
                h.host.cgroup_memory(scope("run-r1111"), ramp * GB)
            used = 20 * GB + h.host.state[2001]["rss"] + ramp * GB
            h.host.memory(h.host.total - used)
        h.run(T0 - 3 * 3600, T0 + 3600 + 1200, before=before)
        self.assertNotIn("run-r1111.scope", {e.get("unit") for e in h.events() if e["event"] in ("warn", "would-stop")})
        stops = h.events("would-stop")
        self.assertTrue(stops)
        self.assertEqual({e["target"]["pid"] for e in stops}, {2001})

    def test_startup_grace_is_five_minutes_and_bounds_the_first_fast_target(self):
        self.assertEqual(rw.DEFAULTS["startup_grace_min"], 5)
        h = Harness(self)
        h.agent(1000, "t1")
        h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "gate run python3 fast.py"])
        h.host.add(1010, 1005, "python3", ["python3", "/x/resource-gate.py", "run", "python3 fast.py"])
        born = T0 + 600

        def before(t):
            h.host.memory(0.03 * h.host.total)
            if t >= born:
                if 1011 not in h.host.state:
                    h.host.add(1011, 1010, "python3", ["python3", "fast.py"], cgroup=scope("run-r1011"))
                size = (t - born) / 60 * GB  # 1 GB/min from the moment it appears
                h.host.set(1011, rss=size)
                h.host.cgroup_memory(scope("run-r1011"), size)
        h.run(T0, T0 + 1800, step=5, before=before)
        first = h.events("would-stop")[0]["t"] - born
        # grace 300 s + a covered 5-min fast window (less 1.5 full ticks of slack) = 9.5 min
        self.assertEqual(first, 570)

    def test_a_lease_field_not_shaped_like_a_gate_name_is_never_logged(self):
        for job, pool, logged in (("render", "job", True), ("x y/../" + PW, "job", False),
                                  ("render", "job " + PW, False)):
            with self.subTest(job=job, pool=pool):
                h = Harness(self)
                h.agent(1000, "t1")
                h.host.add(1005, 1000, "bash", ["/bin/bash"])
                h.host.add(2000, 1005, "python3", ["python3", "/x/resource-gate.py", "run", "--pool", "job"])
                h.lease("job-1", 2000, "t1", pool=pool, job=job)
                update = leaky(h, 2001, "t1", 1.4, 3.5, T0, cgroup=scope("run-r2001"))
                h.run(T0, T0 + 2 * 3600, before=update)
                notice = h.events("notice")[0]
                self.assertEqual("log" in notice, logged)
                self.assertNotIn(PW, h.output())


def disk_writer(test, cfg=None):
    """Owner t1's `node dump.js` (pid 1006) writes 50 MB/s, with a file open on the disk and a deleted /dev/shm file."""
    h = Harness(test, cfg)
    h.agent(1000, "t1")
    h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "node dump.js"])
    h.host.add(1006, 1005, "node", ["node", "dump.js"], rss=0.3 * GB)
    os.symlink("/dev/shm/chrome-blob (deleted)", h.host.proc / "1006/fd/7")
    h.host.disk_file(1006, 8, "big.bin")

    def before(t):
        h.host.set(1006, wbytes=int((t - T0) * 50 * 2 ** 20))
    return h, before


class DiskTest(unittest.TestCase):
    def test_low_disk_names_the_writers_as_evidence(self):
        h, before = disk_writer(self)
        h.host.add(1007, 1005, "node", ["node", "logs.js"], rss=0.1 * GB)

        def both(t):
            before(t)
            h.host.set(1007, wbytes=int((t - T0) * 10 * 2 ** 20))
        h.host.disk_free = 2 * GB
        h.run(T0, T0 + 120, before=both)
        events = h.events("disk-critical")
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual([w["pid"] for w in event["writers"]], [1006, 1007])
        self.assertAlmostEqual(event["writers"][0]["mb_s"], 50, delta=1)
        self.assertIn("evidence, not proof", event["writers_note"])
        self.assertEqual(sorted(event["open_directories"]), ["out (1)", "shm (deleted files) (1)"])
        self.assertEqual(event["writers"][0]["owner"], "t1")

    def test_one_disk_event_per_level_per_episode_listing_writers_from_every_unit(self):
        h, before = disk_writer(self)
        h.agent(1100, "t2")
        h.host.add(1105, 1100, "bash", ["/bin/bash", "-c", "node logs.js"])
        h.host.add(1106, 1105, "node", ["node", "logs.js"], rss=0.1 * GB)

        def both(t):
            before(t)
            h.host.set(1106, wbytes=int((t - T0) * 20 * 2 ** 20))
        h.host.disk_free = 2 * GB
        h.run(T0, T0 + 3 * 3600, before=both)
        events = h.events("disk-critical")
        self.assertEqual(len(events), 1)  # three hours of one episode: one event, not one per unit or per 30 min
        self.assertEqual([(w["pid"], w["owner"]) for w in events[0]["writers"]], [(1006, "t1"), (1106, "t2")])
        h.host.disk_free = 40 * GB  # the episode ends
        h.run(T0 + 3 * 3600, T0 + 3 * 3600 + 120, before=both)
        h.host.disk_free = 2 * GB  # and a new one starts
        h.run(T0 + 3 * 3600 + 120, T0 + 3 * 3600 + 240, before=both)
        self.assertEqual(len(h.events("disk-critical")), 2)

    def test_a_filling_disk_is_assessed_only_when_the_table_changes(self):
        h, before = disk_writer(self)
        free = {"v": 30 * GB}

        def filling(t):
            before(t)
            free["v"] -= 30 * 2 ** 20 * 5  # 30 MB/s
            h.host.disk_free = int(free["v"])
        calls = []
        real = h.host.fs.fd_targets
        h.host.fs.fd_targets = lambda pid: calls.append(pid) or real(pid)
        h.run(T0, T0 + 600, step=5, before=filling)
        self.assertEqual([e["event"] for e in h.events() if e["event"].startswith("disk-")], ["disk-warn"])
        self.assertLessEqual(len(calls), 3)


class RateLimitTest(unittest.TestCase):
    def test_the_same_event_for_the_same_unit_is_logged_at_most_once_per_window(self):
        h = Harness(self, {"event_repeat_min": 30})
        wd = h.wd
        self.assertTrue(wd.report(T0, "warn", "u1", lambda: {}))
        self.assertFalse(wd.report(T0 + 1799, "warn", "u1", lambda: 1 / 0))  # not even built
        self.assertTrue(wd.report(T0 + 10, "notice", "u1", lambda: {}))   # another kind
        self.assertTrue(wd.report(T0 + 10, "warn", "u2", lambda: {}))     # another unit
        self.assertTrue(wd.report(T0 + 1800, "warn", "u1", lambda: {}))

    def test_the_host_logs_at_most_max_events_per_hour_and_counts_what_it_held_back_by_kind(self):
        h = Harness(self, {"max_events_per_hour": 5})
        wd = h.wd
        logged = [wd.report(T0 + i, "warn", f"u{i}", lambda: {}) for i in range(12)]
        logged += [wd.report(T0 + 20, "notice", "u0", lambda: {}), wd.report(T0 + 21, "disk-warn", "disk", lambda: {})]
        logged.append(wd.report(T0 + 22, "warn", "u11", lambda: {}))  # the same one again counts once
        self.assertEqual(logged, [True] * 5 + [False] * 10)
        self.assertEqual(len(h.lines), 5)
        self.assertTrue(wd.report(T0 + 3600.5, "warn", "u99", lambda: {}))
        self.assertEqual(json.loads(h.lines[-1])["suppressed_events"], {"disk-warn": 1, "notice": 1, "warn": 7})
        self.assertNotIn("suppressed_events", json.loads(h.lines[0]))

    def test_would_stop_and_host_critical_have_their_own_cap_and_the_first_of_each_always_passes(self):
        h = Harness(self, {"max_events_per_hour": 2, "max_urgent_events_per_hour": 3})
        wd = h.wd
        for i in range(2):
            self.assertTrue(wd.report(T0 + i, "warn", f"u{i}", lambda: {}))
        self.assertFalse(wd.report(T0 + 2, "warn", "u2", lambda: {}))
        self.assertEqual([wd.report(T0 + 3 + i, "would-stop", f"u{i}", lambda: {}) for i in range(5)],
                         [True, True, True, False, False])  # they do not use up the ordinary cap, nor it theirs
        self.assertTrue(wd.report(T0 + 10, "host-critical", "host", lambda: {}))  # the hour's first, over the cap
        self.assertFalse(wd.report(T0 + 11, "host-critical", "host-2", lambda: {}))
        self.assertTrue(wd.report(T0 + 3602, "warn", "u9", lambda: {}))
        self.assertEqual([(r["event"], r.get("suppressed_events")) for r in map(json.loads, h.lines[2:])],
                         [("would-stop", {"warn": 1}), ("would-stop", None), ("would-stop", None),
                          ("host-critical", {"would-stop": 2}), ("warn", {"host-critical": 1})])

    def test_at_most_five_would_stops_per_tick_and_the_rest_are_counted(self):
        h = Harness(self)
        growers = [leaky(h, 3000 + i, f"t{i}", 6.0 + i / 10, 1.0, T0, cmd=("blender", "-b", f"s{i}.blend"))
                   for i in range(7)]

        def before(t):
            for grow in growers:
                grow(t)
            h.host.memory(0.03 * h.host.total)
        h.run(T0, T0 + 1900, before=before)
        stops = h.events("would-stop")
        first = [e for e in stops if e["t"] == stops[0]["t"]]
        self.assertEqual([(e["rank"], e["of"], e["pid"]) for e in first], [(i + 1, 7, 3006 - i) for i in range(5)])
        # ranks 6 and 7 are named in the same tick, by unit and pid only
        self.assertEqual(first[0]["suppressed_events"], {"would-stop": 2})
        self.assertEqual(first[0]["suppressed_would_stops"],
                         [{"unit": f"tree:{pid}:{pid * 10}", "pid": pid} for pid in (3001, 3000)])
        self.assertTrue(all("suppressed_would_stops" not in e for e in first[1:]))
        self.assertNotIn("s0.blend", h.output())

    def test_a_would_stop_held_by_the_urgent_cap_is_named_in_the_next_logged_event(self):
        h = Harness(self, {"max_urgent_events_per_hour": 2})
        growers = [leaky(h, 3000 + i, f"t{i}", 6.0 + i / 10, 1.0, T0) for i in range(3)]

        def before(t):
            for grow in growers:
                grow(t)
            h.host.memory(0.03 * h.host.total)
        h.run(T0, T0 + 2 * 3600, before=before)
        stops = h.events("would-stop")
        first = stops[0]
        self.assertEqual((first["rank"], first["pid"]), (1, 3002))
        self.assertFalse([e for e in stops if e["t"] == first["t"] and e is not first])  # ranks 2 and 3 held by the cap
        after = [e for e in h.events() if e["t"] > first["t"] and e["event"] != "would-stop-held"]
        self.assertTrue(after)
        named = {row["pid"] for row in after[0]["suppressed_would_stops"]}
        self.assertTrue({3001, 3000} <= named, after[0])
        self.assertTrue(all(set(row) == {"unit", "pid"} for e in after for row in e.get("suppressed_would_stops", [])))

    def test_a_would_stop_held_by_the_urgent_cap_is_named_in_the_same_tick_by_a_held_line(self):
        h = Harness(self, {"max_urgent_events_per_hour": 2})
        growers = [leaky(h, 3000 + i, f"t{i}", 6.0 + i / 10, 1.0, T0) for i in range(3)]

        def before(t):
            for grow in growers:
                grow(t)
            h.host.memory(0.03 * h.host.total)
        h.run(T0, T0 + 2 * 3600, before=before)
        first = h.events("would-stop")[0]
        held = h.events("would-stop-held")
        same_tick = [e for e in held if e["t"] == first["t"]]
        self.assertEqual([(e["pid"], e["unit"], e["rank"], e["of"]) for e in same_tick],
                         [(3001, "tree:3001:30010", 2, 3), (3000, "tree:3000:30000", 3, 3)])
        self.assertTrue(all(set(e) == {"t", "event", "host", "unit", "pid", "rank", "of"} for e in held), held)
        per_unit = {}
        for e in held:
            per_unit.setdefault(e["unit"], []).append(e["t"])
        for times in per_unit.values():
            self.assertTrue(all(b - a >= 1800 for a, b in zip(times, times[1:])), times)
        held_lines = [line for line in h.lines if json.loads(line)["event"] == "would-stop-held"]
        self.assertEqual(len(held_lines), len(held))
        self.assertTrue(all("blender" not in line and len(line) < 128 + len(rw.HOST) for line in held_lines), held_lines)

    def test_held_lines_have_their_own_cap_of_six_an_hour_and_the_rest_are_counted(self):
        h = Harness(self, {"max_urgent_events_per_hour": 2})
        wd = h.wd

        def stop(t, i):
            return wd.report(t, "would-stop", f"u{i}", lambda: {}, name={"unit": f"tree:{i}:1", "pid": i, "rank": 1, "of": 1})
        self.assertEqual([stop(T0 + i, i) for i in range(10)], [True, True] + [False] * 8)
        held = [json.loads(line) for line in h.lines if json.loads(line)["event"] == "would-stop-held"]
        self.assertEqual([e["pid"] for e in held], [2, 3, 4, 5, 6, 7])  # the 7th and 8th in the hour are dropped
        self.assertFalse(stop(T0 + 20, 2))  # the same held unit again: no second line
        self.assertEqual(len(h.lines), 8)
        self.assertTrue(all("suppressed_events" not in e for e in held))
        self.assertTrue(wd.report(T0 + 30, "warn", "w", lambda: {}))
        self.assertEqual(json.loads(h.lines[-1])["suppressed_events"], {"would-stop": 8, "would-stop-held": 2})
        self.assertEqual(rw.DEFAULTS["max_would_stop_held_per_hour"], 6)
        self.assertEqual(json.loads((ROOT / "deploy/runaway-watch.example.json").read_text())
                         ["max_would_stop_held_per_hour"], 6)
        for bad in (0, 13):
            self.assertTrue(rw.validate({"max_would_stop_held_per_hour": bad}), bad)

    def test_one_events_failure_does_not_stop_the_others(self):
        h, before = runaway(self)
        h.agent(1100, "t2")
        h.host.add(3000, 1100, "python3", ["python3", "/x/resource-gate.py", "run", "x"])
        second = leaky(h, 3001, "t2", 3.0, 4.0, T0, cgroup=scope("run-r3001"), cmd=("python3", "train.py"))
        bad = unit_key("run-r3001")
        real = h.wd.unit_fields

        def unit_fields(unit, now, proj=None):
            if unit.key == bad:
                raise KeyError("fields for " + FAKE_GITHUB)
            return real(unit, now, proj)
        h.wd.unit_fields = unit_fields

        def both(t):
            before(t)
            second(t)
            h.host.memory(h.host.total - 18 * GB - h.host.state[2001]["rss"] - h.host.state[3001]["rss"])
            h.host.disk_free = 2 * GB
            h.host.set(2001, wbytes=int((t - T0) * 40 * 2 ** 20))
        h.run(T0, T0 + 3600, step=5, before=both)
        kinds = {e["event"] for e in h.events()}
        self.assertTrue({"warn", "would-stop", "host-critical", "disk-critical", "tick-failed"} <= kinds, kinds)
        self.assertEqual({e["unit"] for e in h.events() if e["event"] in ("warn", "would-stop")}, {"run-r2001.scope"})
        failures = h.events("tick-failed")
        self.assertTrue(all(b["t"] - a["t"] >= 1800 for a, b in zip(failures, failures[1:])))  # once per error type
        self.assertEqual(failures[0]["error"], "KeyError")
        self.assertRegex(failures[0]["where"], r"^runaway-watch\.py:\d+$")
        self.assertEqual(failures[0]["during"], "notice")  # the first event built for the failing unit
        self.assertNotIn(FAKE_GITHUB, h.output())

    def test_tick_failed_logs_the_type_event_and_line_never_the_message(self):
        h = Harness(self)
        ordinary = "the quiet heron counted seven lanterns"  # nothing about it looks like a secret

        def boom():
            raise ValueError(ordinary)
        h.wd.report_safely(T0, "warn", "u1", boom)
        try:
            h.wd.fs.cgroup_bytes(None)  # a real failure inside this module
        except Exception as exc:
            h.wd.failed(T0, exc, "tick")
        self.assertEqual(len(h.lines), 2)
        first, second = (json.loads(line) for line in h.lines)
        self.assertEqual({k: first[k] for k in ("event", "error", "during")},
                         {"event": "tick-failed", "error": "ValueError", "during": "warn"})
        self.assertRegex(first["where"], r"^runaway-watch\.py:\d+$")
        self.assertEqual((second["error"], second["during"]), ("AttributeError", "tick"))
        line = int(second["where"].split(":")[1])
        self.assertIn("lstrip", SOURCE.read_text().splitlines()[line - 1])  # the line that raised
        for word in ordinary.split():
            self.assertNotIn(word, h.output())
        self.assertNotIn("NoneType", h.output())
        self.assertIsNone(rw.raised_at(ValueError("never raised")))

    def test_a_failed_build_records_nothing_as_sent(self):
        h = Harness(self, {"max_events_per_hour": 1})
        with self.assertRaises(ZeroDivisionError):
            h.wd.report(T0, "warn", "u1", lambda: 1 / 0)
        self.assertEqual((h.wd.sent, len(h.wd.windows["max_events_per_hour"]), h.lines), ({}, 0, []))
        self.assertTrue(h.wd.report(T0 + 1, "warn", "u1", lambda: {}))

    def test_a_runaway_hour_stays_within_the_caps(self):
        h, before = runaway(self)
        h.run(T0, T0 + 4 * 3600, step=5, before=before)
        per_key = {}
        for e in h.events():
            per_key.setdefault((e["event"], e.get("unit")), []).append(e["t"])
        for key, times in per_key.items():
            self.assertTrue(all(b - a >= 1800 for a, b in zip(times, times[1:])), key)
        for e in h.events():
            in_hour = [x for x in h.events() if e["t"] - 3600 < x["t"] <= e["t"]]
            self.assertLessEqual(len(in_hour), rw.DEFAULTS["max_events_per_hour"])


class OutputTest(unittest.TestCase):
    def test_production_keeps_no_event_history(self):
        observer = rw.make_observer(dict(rw.DEFAULTS))
        self.assertEqual(observer.events.maxlen, 0)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            observer.host = SimpleNamespace()
            observer.report(T0, "warn", "u1", lambda: {})
        self.assertEqual(len(observer.events), 0)
        self.assertEqual(json.loads(out.getvalue())["event"], "warn")

    def assert_fits_keeping_core(self, record, line):
        self.assertLessEqual(len(line.encode()), 4096, record["event"])
        self.assertLessEqual(rw.LINE_MAX_BYTES, 4096)
        parsed = json.loads(line)
        for key in ("t", "event", "host", "unit", "pid", "level", "reasons", "rank", "of"):
            if key in record:
                self.assertEqual(parsed.get(key), record[key], (record["event"], key))
        return parsed

    def test_adversarial_maximal_events_fit_4_kb_as_json_keeping_what_identifies_them(self):
        """Every string an agent controls at its longest: the longest command summary, and cwd and directory names
        in characters that JSON escapes to six bytes each; a would-stop that also names 20 held would-stops with
        the longest unit names systemd allows."""
        wide = "ü" * 250
        cmd = ["pnpm", "run-script", "s" * 64] + ["--" + "o" * 31] * 9 + [wide] * 40
        h, before = runaway(self, cmd=tuple(cmd))
        for i in range(12):
            h.host.add(5000 + i, 500, "node", ["node", "x" * 64] + ["--" + "o" * 31] * 9, rss=(0.5 + i / 10) * GB,
                       env={"HC_TERMINAL_ID": "t5"})
        for pid in (2001, 5000, 5001):
            (h.host.proc / str(pid) / "cwd").unlink()
            os.symlink("/" + wide, h.host.proc / str(pid) / "cwd")
            for fd in range(10, 16):
                os.symlink("/" + "/".join(["é" * 60 + str(fd)] * 6) + "/f", h.host.proc / str(pid) / "fd" / str(fd))
            h.host.set(pid, wbytes=0)

        def worst(t):
            before(t)
            for pid in (2001, 5000, 5001):
                h.host.set(pid, wbytes=int((t - T0) * 40 * 2 ** 20))
            h.host.disk_free = 2 * GB
        h.run(T0, T0 + 3600, before=worst)
        records = {e["event"]: e for e in h.events()}
        self.assertTrue({"would-stop", "host-critical", "disk-critical", "warn"} <= records.keys(), records.keys())
        self.assertEqual(len(records["host-critical"]["units"]), 10)
        self.assertEqual(len(records["disk-critical"]["writers"]), 3)
        self.assertIn("top_process", records["would-stop"])
        for record, line in zip(h.events(), h.lines):
            self.assert_fits_keeping_core(record, line)
        stop = {**records["would-stop"], "suppressed_events": {"would-stop": 20, "warn": 60},
                "suppressed_would_stops": [{"unit": f"{i:02d}" + "r" * 249 + ".scope", "pid": 4_000_000 + i}
                                           for i in range(20)]}
        parsed = self.assert_fits_keeping_core(stop, rw.render(stop))
        self.assertEqual([row["pid"] for row in parsed["suppressed_would_stops"]], [4_000_000 + i for i in range(20)])
        self.assertEqual(parsed["target"]["pid"], 2001)
        disk = self.assert_fits_keeping_core(records["disk-critical"], rw.render(records["disk-critical"]))
        self.assertEqual([w["pid"] for w in disk["writers"]], [w["pid"] for w in records["disk-critical"]["writers"]])
        host = self.assert_fits_keeping_core(records["host-critical"], rw.render(records["host-critical"]))
        self.assertEqual([row["pid"] for row in host["units"]], [row["pid"] for row in records["host-critical"]["units"]])
        print(f"\nlongest line {max(len(line) for line in h.lines)} bytes over {len(h.lines)} lines")

    def test_any_record_is_cut_to_the_line_limit(self):
        huge = {"t": T0, "event": "warn", "host": "h", "unit": "\u00fc" * 5000,
                **{f"f{i}": ["\u00e9" * 5000] * 50 for i in range(50)}}
        line = rw.render(huge)
        self.assertLessEqual(len(line.encode()), rw.LINE_MAX_BYTES)
        self.assertTrue(json.loads(line)["clipped"])
        self.assertEqual(json.loads(line)["event"], "warn")
        small = {"t": T0, "event": "warn", "command": "node x.js"}
        self.assertEqual(json.loads(rw.render(small)), small)

    def test_each_event_is_one_json_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rw.stdout_log({"event": "x", "command": "a\x1b[31mb\nc\u009bd"})
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertNotRegex(lines[0], "[\x00-\x1f\x7f-\x9f]")
        self.assertEqual(json.loads(lines[0])["command"], "a\x1b[31mb\nc\u009bd")

    def test_every_event_logs_commands_as_summaries(self):
        """The unit's command, would-stop's target, the host table's rows and the disk writers."""
        cmd = ("blender", "-b", "/home/ubuntu/renders/scene.blend", "--render-key", FAKE_API_KEY, "-o", FAKE_HEX)
        h, before = runaway(self, cmd=cmd)

        def writing(t):
            before(t)
            h.host.set(2001, wbytes=int((t - T0) * 40 * 2 ** 20))
            h.host.disk_free = 2 * GB
        h.run(T0, T0 + 3600, before=writing)
        summary = "blender -b --render-key -o (+3 args)"
        events = {e["event"]: e for e in h.events()}
        self.assertTrue({"notice", "would-stop", "host-critical", "disk-critical"} <= events.keys(), events.keys())
        self.assertEqual(events["notice"]["command"], summary)
        self.assertEqual(events["would-stop"]["target"]["command"], summary)
        self.assertIn(summary, [row["command"] for row in events["host-critical"]["units"]])
        self.assertEqual(events["disk-critical"]["writers"][0]["command"], summary)
        for line in h.lines:
            self.assertIn("host", json.loads(line))
        for value in (FAKE_API_KEY, FAKE_HEX[:12], "scene.blend", "renders"):
            self.assertNotIn(value, h.output())

    def test_a_unit_event_names_its_largest_process(self):
        """An agent's Bash tool runs `zsh -c 'source <snapshot> && eval ...'`; the worker below it is what grows."""
        h = Harness(self)
        h.agent(1000, "t1")
        code = "source /home/ubuntu/.claude/shell-snapshots/snapshot-zsh-1.sh && eval 'python3 train.py' < /dev/null"
        h.host.add(1005, 1000, "zsh", ["/bin/zsh", "-c", code], rss=0.01 * GB)
        h.host.add(1006, 1005, "python3", ["python3", "train.py", "--lr", "3"], rss=1 * GB)

        def before(t):
            h.host.set(1006, rss=(1 + 6 * (t - T0) / 3600) * GB)
            h.host.memory(h.host.total - 22 * GB - h.host.state[1006]["rss"])
        h.run(T0, T0 + 3600, before=before)
        notice = h.events("notice")[0]
        self.assertEqual((notice["pid"], notice["command"]), (1005, "zsh -c source (+1 arg)"))
        self.assertEqual(notice["top_process"], {"pid": 1006, "command": "python3 train.py --lr (+1 arg)"})

    def test_off_linux_it_says_so_and_exits(self):
        if rw.LINUX:
            self.skipTest("Linux")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = rw.once(SimpleNamespace(config="/nonexistent"))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["event"], "unsupported")


class ConfigTest(unittest.TestCase):
    def write(self, data, mode=0o600):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        os.chmod(path, mode)
        return path

    def test_invalid_configs_fall_back_to_defaults(self):
        cases = {
            "bad type": {"leak_r2": "high"},
            "out of bounds": {"stop_headroom_pct": 0},
            "unknown key": {"enforce_signals": True},
            "removed key": {"coordinator": "akasha-master"},
            "inconsistent": {"warn_projection_min": 200, "notice_projection_min": 100},
            "float for int": {"max_events_per_hour": 2.5},
            "nan": '{"leak_r2": NaN}',
            "not json": "{leak_r2: 1",
            "not an object": "[1, 2]",
            "deeply nested": "[" * 60000,
        }
        for name, data in cases.items():
            with self.subTest(name):
                cfg, problems = rw.load_config(self.write(data))
                self.assertTrue(problems)
                self.assertEqual(cfg, rw.DEFAULTS)

    def test_no_enforcement_or_messaging_keys_exist(self):
        for key in rw.DEFAULTS:
            self.assertNotRegex(key, r"enforce|hold|coordinator|hc_|term_grace|stop_interval|du_")

    def test_writable_config_is_refused(self):
        cfg, problems = rw.load_config(self.write({"leak_r2": 0.95}, mode=0o666))
        self.assertIn("writable", problems[0])
        self.assertEqual(cfg, rw.DEFAULTS)

    def test_valid_and_missing_configs(self):
        cfg, problems = rw.load_config(self.write({"max_events_per_hour": 20, "protected": ["x"]}))
        self.assertEqual(problems, [])
        self.assertEqual(cfg["max_events_per_hour"], 20)
        cfg, problems = rw.load_config(Path("/nonexistent/runaway-watch.json"))
        self.assertEqual((cfg, problems), (rw.DEFAULTS, []))

    def test_defaults_and_the_example_are_valid(self):
        self.assertEqual(rw.validate(dict(rw.DEFAULTS)), [])
        example = json.loads((ROOT / "deploy/runaway-watch.example.json").read_text())
        self.assertEqual(rw.validate(example), [])

    def test_config_must_be_a_regular_file_opened_without_following_links(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        real = Path(directory.name) / "real.json"
        real.write_text(json.dumps({"leak_r2": 0.95}))
        os.chmod(real, 0o600)
        link = Path(directory.name) / "config.json"
        os.symlink(real, link)
        cfg, problems = rw.load_config(link)
        self.assertTrue(problems)
        self.assertEqual(cfg, rw.DEFAULTS)
        big = Path(directory.name) / "big.json"
        big.write_text('{"protected": [' + ",".join(['"x"'] * 100) + "]" + " " * 70000 + "}")
        os.chmod(big, 0o600)
        cfg, problems = rw.load_config(big)
        self.assertTrue(problems)


IMPORTS = {"argparse", "collections", "fnmatch", "gc", "json", "math", "os", "re", "signal", "socket", "stat",
           "sys", "time"}
FROM_IMPORTS = {("__future__", "annotations"), ("pathlib", "Path")}
ALIASES = {("stat", "statmod")}
# The only ways the restricted modules may be used: as the base of these attributes, nothing else.
ATTRIBUTES = {
    "os": {"environ", "getuid", "getpid", "open", "read", "close", "fstat", "listdir", "readlink", "statvfs",
           "sysconf", "path", "O_RDONLY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"},
    "socket": {"gethostname", "socket", "AF_UNIX", "SOCK_DGRAM"},
    "signal": {"signal", "SIGTERM", "SIGINT"},
    "sys": {"platform"},
}
SECOND_LEVEL = {("os", "path"): {"basename", "dirname"}, ("os", "environ"): {"get"}}
OPEN_FLAGS = {"O_RDONLY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC"}
# Methods that write, delete, connect or start something, on whatever object.
NEVER = {"write_text", "write_bytes", "unlink", "rename", "replace", "mkdir", "rmdir", "touch", "chmod", "chown",
         "symlink_to", "hardlink_to", "truncate", "bind", "listen", "accept", "connect", "connect_ex", "send",
         "sendall", "sendmsg", "sendfile", "kill", "killpg", "system", "popen", "fork", "spawn", "write", "remove"}
BANNED_NAMES = {"exec", "eval", "compile", "__import__", "globals", "locals", "vars", "breakpoint", "getattr",
                "hasattr", "delattr", "__builtins__", "importlib", "modules"}


def is_attr(node, base, attr):
    return (isinstance(node, ast.Attribute) and node.attr == attr and isinstance(node.value, ast.Name)
            and node.value.id == base)


def violations(source: str) -> list:
    """Everything in `source` outside the observer's allow-list. Empty means it can only read and log."""
    tree = ast.parse(source)
    parent = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = []
    for node in ast.walk(tree):
        where = f"line {getattr(node, 'lineno', '?')}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name not in IMPORTS or (alias.asname and (alias.name, alias.asname) not in ALIASES):
                    found.append(f"{where}: import {alias.name} as {alias.asname}")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if (node.module, alias.name) not in FROM_IMPORTS or alias.asname:
                    found.append(f"{where}: from {node.module} import {alias.name}")
        elif isinstance(node, ast.Name):
            if node.id in BANNED_NAMES:
                found.append(f"{where}: {node.id}")
            if node.id in ATTRIBUTES:
                up = parent.get(node)
                if not (isinstance(up, ast.Attribute) and up.value is node and isinstance(node.ctx, ast.Load)
                        and up.attr in ATTRIBUTES[node.id]):
                    found.append(f"{where}: {node.id} used other than as {node.id}.<allowed>")
                elif (node.id, up.attr) in SECOND_LEVEL:
                    above = parent.get(up)
                    if not (isinstance(above, ast.Attribute) and above.attr in SECOND_LEVEL[(node.id, up.attr)]):
                        found.append(f"{where}: {node.id}.{up.attr} used other than through an allowed name")
        elif isinstance(node, ast.Attribute):
            if node.attr in NEVER or node.attr == "modules":
                found.append(f"{where}: .{node.attr}")
            if node.attr == "open" and not is_attr(node, "os", "open"):
                found.append(f"{where}: .open on something other than os")
            if node.attr == "sendto":
                call = parent.get(node)
                if not (is_attr(node.value, "self", "sock") and isinstance(call, ast.Call) and call.func is node
                        and len(call.args) == 2 and is_attr(call.args[1], "self", "address") and not call.keywords):
                    found.append(f"{where}: sendto other than self.sock.sendto(..., self.address)")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id == "open":
                if not (len(node.args) == 2 and not node.keywords and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == "rb"):
                    found.append(f"{where}: open() other than with a literal 'rb'")
            if isinstance(func, ast.Name) and func.id == "setattr":
                if not (node.args and isinstance(node.args[0], ast.Name) and node.args[0].id == "self"):
                    found.append(f"{where}: setattr on something other than self")
            if is_attr(func, "os", "open"):
                flags = node.args[1] if len(node.args) > 1 else None
                names = {n.attr for n in ast.walk(flags) if isinstance(n, ast.Attribute)} if flags else set()
                shapes_ok = flags is not None and all(isinstance(n, (ast.BinOp, ast.BitOr, ast.Attribute, ast.Name,
                                                                     ast.Load)) for n in ast.walk(flags))
                if not shapes_ok or names != OPEN_FLAGS or node.keywords:
                    found.append(f"{where}: os.open flags other than {sorted(OPEN_FLAGS)}")
            if is_attr(func, "socket", "socket"):
                if not (len(node.args) == 2 and not node.keywords and is_attr(node.args[0], "socket", "AF_UNIX")
                        and is_attr(node.args[1], "socket", "SOCK_DGRAM")):
                    found.append(f"{where}: socket.socket other than (AF_UNIX, SOCK_DGRAM)")
    return found


class ObserveOnlyTest(unittest.TestCase):
    """The source can only observe: an allow-list over its syntax tree, and proof the allow-list catches things."""

    HOSTILE = [
        "from os import remove as _r",
        "import os as _o; _o.remove",
        "m = os; m.remove",
        "path.open('w')",
        "sys.modules['os'].remove",
        "socket.socket(2,2).sendto(...)",
        "getattr(Path('x'),'unlink')()",
        # and a few more of the same families
        "import subprocess",
        "os.remove('x')",
        "os.kill(1, 9)",
        "f(os)",
        "x = os.environ",
        "os.path.join('a', 'b').strip()",
        "open('x', 'w')",
        "open('x', mode='rb')",
        "os.open('x', os.O_WRONLY | os.O_CREAT)",
        "self.sock.sendto(b'x', ('1.2.3.4', 53))",
        "signal.pthread_kill(1, 9)",
        "eval('1')",
        "__import__('os')",
        "setattr(os, 'x', 1)",
        "Path('x').write_text('y')",
        "import stat as s",
        "from pathlib import PurePath",
        "socket.socket(socket.AF_INET, socket.SOCK_DGRAM)",
    ]

    def test_the_module_is_within_the_allow_list(self):
        self.assertEqual(violations(SOURCE.read_text()), [])

    def test_the_checker_catches_each_hostile_construct(self):
        source = SOURCE.read_text()
        for construct in self.HOSTILE:
            with self.subTest(construct=construct):
                self.assertTrue(violations(source + "\n" + construct + "\n"), construct)

    def test_imports_are_exactly_the_allowed_set(self):
        tree = ast.parse(SOURCE.read_text())
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        self.assertEqual(imported, IMPORTS)
        self.assertEqual({(node.module, alias.name) for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                          for alias in node.names}, FROM_IMPORTS)

    def test_files_are_opened_read_only(self):
        calls = [n for n in ast.walk(ast.parse(SOURCE.read_text())) if isinstance(n, ast.Call)]
        self.assertEqual(len([c for c in calls if is_attr(c.func, "os", "open")]), 2)
        self.assertTrue([c for c in calls if isinstance(c.func, ast.Name) and c.func.id == "open"])

    def test_hc_appears_only_as_a_process_name_to_recognise(self):
        """`hc` is a manager that cuts process trees into units and a name never to target; it is never run."""
        source = SOURCE.read_text()
        self.assertEqual(source.count('"hc", '), 2)
        for line in source.splitlines():
            if '"hc", ' in line:
                self.assertTrue(line.startswith(("MANAGERS = [", "BUILTIN_PROTECTED = [")) or line.startswith(" " * 21), line)
        self.assertNotRegex(source.replace('"hc", ', ""), r"\bhc\b")

    def test_the_unit_file(self):
        text = UNIT_FILE.read_text()
        settings = {}
        for line in text.splitlines():
            if "=" in line and not line.startswith("#"):
                key, _, value = line.partition("=")
                settings.setdefault(key, value)
        self.assertTrue(settings["ExecStart"].startswith("/usr/bin/python3 -I "), settings["ExecStart"])
        self.assertEqual(settings["LimitCORE"], "0")
        self.assertEqual(settings["MemoryMax"], "256M")
        self.assertEqual(settings["MemoryHigh"], "192M")
        self.assertNotIn("PYTHONDONTWRITEBYTECODE", text)
        for gone in ("MemoryMin", "CPUWeight", "IOSchedulingClass", "IOSchedulingPriority"):
            self.assertNotIn(gone, settings)
        self.assertNotIn("XDG_RUNTIME_DIR", text)
        self.assertIn("OOMScoreAdjust", settings)  # it starts no child that could inherit these
        self.assertIn("Nice", settings)

    def test_a_crash_loop_is_bounded_by_the_unit_file(self):
        """Every start resets the caps, so the restart delay and journald's per-unit rate limit bound a crash loop.
        journald multiplies the burst by a free-space factor of at most 4, so 4 bursts are at most 100 lines an
        hour; at that factor they also pass a normal hour: every ordinary and urgent event plus a started line."""
        settings = dict(line.split("=", 1) for line in UNIT_FILE.read_text().splitlines()
                        if "=" in line and not line.startswith("#"))
        self.assertEqual(settings["Restart"], "always")
        self.assertGreaterEqual(int(settings["RestartSec"]), 30)
        self.assertEqual(settings["LogRateLimitIntervalSec"], "1h")
        normal_hour = (rw.DEFAULTS["max_events_per_hour"] + rw.DEFAULTS["max_urgent_events_per_hour"]
                       + rw.DEFAULTS["max_would_stop_held_per_hour"] + 2)
        self.assertGreater(4 * int(settings["LogRateLimitBurst"]), normal_hour)
        self.assertLessEqual(4 * int(settings["LogRateLimitBurst"]), 100)


class TokenShapeTest(unittest.TestCase):
    def test_no_literal_in_this_file_has_a_token_shape(self):
        text = Path(__file__).read_text()
        for shape in (r"AKIA[0-9A-Z]{16}", r"gh[pousr]_[A-Za-z0-9]{20,}", r"\bsk-[A-Za-z0-9_-]{16,}",
                      r"xox[abposr]-[A-Za-z0-9-]{10,}", r"eyJ[A-Za-z0-9_-]{8,}\.", r"\b[0-9a-f]{32,}\b",
                      r"(?<![\w/.~-])(?=[\w+/]*[A-Z])(?=[\w+/]*[a-z])[A-Za-z0-9+][A-Za-z0-9+/]{31,}={0,2}",
                      r"tok_live_\w+"):
            with self.subTest(shape=shape):
                self.assertEqual(re.findall(shape, text), [])


def clock(hhmm: str) -> float:
    parts = [int(x) for x in hhmm.split(":")]
    return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)


def hhmmss(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class OutageReplayTest(unittest.TestCase):
    """2026-12-02 mmc-bot (8 CPU, 32 GB, no swap), revision R1, replayed into the event log.

    Blender (gate job `render`, terminal t1) grows linearly from 0.4 GB at 00:12 to 9.7 GB at 07:08.
    Ordinary load: four agents (0.6 GB each), Herdr, postgres 1.3 GB, an ungated ts-node dev server
    3.0 GB, a steady gated tsc 2.4 GB from 05:40, and gated jest runs of 3.0 GB at 06:15, 3.5 GB at 06:35 and
    3.0 GB at 06:58 (admitted while the gate still saw 10% available; each ramps up, then jitters).
    Unattributed base memory is set so MemAvailable reaches ~0 at 07:08. Memory PSI follows headroom.
    """

    MIDNIGHT = T0
    START, END = clock("00:00"), clock("07:08:50")

    def replay(self, staggered=False):
        """Run the trace; with `staggered`, each jest run starts 4 workers 90 s apart, plateauing after 5.5 min."""
        h = Harness(self)
        midnight = self.MIDNIGHT
        noise = random.Random(20261202)
        agents = {1000: "t1", 1100: "t2", 1200: "t3", 1300: "t4"}
        for pid, terminal in agents.items():
            h.agent(pid, terminal, comm="codex" if pid == 1200 else "claude")
        h.host.add(200, 1, "postgres", ["/usr/lib/postgresql/16/bin/postgres", "-D", "/var/lib/postgresql/16/main"],
                   rss=1.3 * GB, uid=113, cgroup="/system.slice/postgresql@16-main.service")
        h.host.add(1310, 1300, "bash", ["/bin/bash", "-c", "npm run dev"], rss=0.005 * GB)
        h.host.add(1311, 1310, "node", ["node", "node_modules/.bin/ts-node", "src/server.ts"], rss=3.0 * GB)
        # Blender: gate job service -> gate run -> transient scope.
        h.host.add(2000, 400, "python3", ["python3", "/x/resource-gate.py", "run", "--wait", "--pool", "job", "--name", "render",
                                          "--", "blender", "-b", "scene.blend"],
                   cgroup=f"{USER}/gate-background.slice/gate-job-render.service", env={"HC_TERMINAL_ID": "t1"})
        h.lease("job-1", 2000, "t1", pool="job", job="render", command="blender -b scene.blend -a",
                started=midnight + clock("00:11:53"))
        (h.gate_state / "jobs").mkdir()
        (h.gate_state / "jobs/render.log").write_text("Fra:1203 Mem:9100M | Rendering 12/64 samples\n")
        blender_scope = scope("run-r2001")
        h.host.add(2001, 2000, "blender", ["blender", "-b", "scene.blend", "-a"], cgroup=blender_scope,
                   env={"HC_TERMINAL_ID": "t1"})

        def blender(t):
            if t < clock("00:12"):
                return 0.0
            return 0.4 + (9.7 - 0.4) * (t - clock("00:12")) / (clock("07:08") - clock("00:12"))

        # Gated runs: (agent, gate pid, scope pid, start, plateau GB, ramp seconds, command)
        runs = [(1100, 1110, 1111, clock("05:40"), 2.4, 60, ["node", "tsc", "--noEmit"]),
                (1200, 1210, 1211, clock("06:15"), 3.0, 120, ["node", "jest", "--ci"]),
                (1300, 1320, 1321, clock("06:35"), 3.5, 120, ["node", "jest"]),
                (1100, 1120, 1121, clock("06:58"), 3.0, 180, ["node", "jest", "src"])]
        jitter = {run[2]: 0.0 for run in runs}

        def run_size(run, t):
            _, _, spid, start, plateau, ramp, cmd = run
            if t < start:
                return None
            if staggered and cmd[1] == "jest":
                ramp = 330
                size = sum(plateau / 4 * min(1.0, max(t - start - k * 90, 0) / 60) for k in range(4))
            else:
                size = plateau * min(1.0, (t - start) / ramp)
            return size + (jitter[spid] if t - start >= ramp else 0.0)

        static = 4 * 0.6 + 0.2 + 1.3 + 3.0 + 0.005
        end_load = static + blender(self.END) + sum(run[4] for run in runs)
        base = 32 - end_load - 0.02
        state = {"avg10": 0.0, "avg60": 0.0, "io10": 0.0, "io60": 0.0, "last_full": None}

        def before(t):
            now = t - midnight
            used = base + static + blender(now)
            full_tick = state["last_full"] is None or now - state["last_full"] >= 30
            if full_tick:
                state["last_full"] = now
                h.host.set(1311, rss=(3.0 + noise.uniform(-0.03, 0.03)) * GB)
                if now >= clock("00:11:53"):
                    h.host.cgroup_memory(blender_scope, blender(now) * GB)
                    h.host.set(2001, rss=blender(now) * GB)
                for run in runs:
                    agent, gpid, spid, start, plateau, ramp, cmd = run
                    if now >= start and gpid not in h.host.state:
                        shell = agent + 5 if gpid != 1120 else agent + 6
                        if shell not in h.host.state:
                            h.host.add(shell, agent, "bash", ["/bin/bash", "-c", "gate run"], rss=0.005 * GB)
                        h.host.add(gpid, shell, "python3", ["python3", "/x/resource-gate.py", "run", " ".join(cmd)])
                        h.host.add(spid, gpid, "node", cmd, cgroup=scope(f"run-r{spid}"))
                        h.lease(f"run-{gpid}", gpid, agents[agent], command=" ".join(cmd), started=midnight + start)
                    if now >= start:
                        jitter[spid] = noise.uniform(-0.15, 0.15) if plateau > 2.5 else noise.uniform(-0.03, 0.03)
                        h.host.cgroup_memory(scope(f"run-r{spid}"), run_size(run, now) * GB)
                for pid in agents:
                    h.host.set(pid, cpu=h.host.state[pid]["cpu"] + 7)
            used += sum(run_size(run, now) or 0.0 for run in runs)
            headroom = max(32 - used, 0.0)
            h.host.memory(headroom * GB)
            stall = min(max((2.5 - headroom) / 2.5, 0.0), 1.0)
            for key, window, scale in (("avg10", 10, 80), ("avg60", 60, 80), ("io10", 10, 95), ("io60", 60, 95)):
                state[key] += (stall * scale - state[key]) * (1 - math.exp(-5 / window))
            h.host.pressure(state["avg10"], state["avg60"], state["io10"], state["io60"])

        h.run(midnight + self.START, midnight + self.END, step=5, before=before)

        unit = "run-r2001.scope"
        times = {}
        for kind in ("notice", "warn", "would-stop"):
            hits = h.events(kind, unit)
            times[kind] = hits[0]["t"] - midnight if hits else None
        hosts = [e for e in h.events() if e["event"].startswith("host-")]
        times["host"] = hosts[0]["t"] - midnight if hosts else None
        shown = {k: hhmmss(v) if v is not None else None for k, v in times.items()}
        print(f"\nreplay 2026-12-02 mmc-bot{' (staggered jest startup)' if staggered else ''}: {shown}, "
              f"{len(h.lines)} log lines")
        return h, times, shown, unit

    def test_replay(self):
        h, times, shown, unit = self.replay()
        # R1 windows.
        self.assertTrue(clock("02:00") <= times["notice"] <= clock("02:30"), shown)
        self.assertTrue(clock("06:55") <= times["warn"] < self.END, shown)
        self.assertTrue(times["warn"] <= times["would-stop"] < self.END, shown)
        self.assertTrue(clock("06:55") <= times["host"] < self.END, shown)
        # The times this implementation produces for that trace.
        self.assertEqual(shown, {"notice": "02:17:30", "warn": "06:59:40", "would-stop": "07:00:00", "host": "06:59:40"})
        stops = h.events("would-stop")
        self.assertEqual({e["target"]["pid"] for e in stops}, {2001})
        flagged = {e["unit"] for e in h.events() if e["event"] in ("notice", "warn", "would-stop")}
        self.assertEqual(flagged, {unit}, flagged)
        notice = h.events("notice", unit)[0]
        self.assertEqual(notice["owner"], "t1")
        self.assertIn("leak_fit", notice)
        self.assertEqual(notice["log"], "render.log")
        self.assertNotIn("Fra:1203", h.output())
        self.assertLessEqual(len(h.lines), 30)  # seven hours, a few dozen lines at most

    def test_replay_with_slow_staggered_test_startup(self):
        """Test runs whose workers take 5-6 min to plateau are never counted as growing or named over the leak."""
        h, times, shown, unit = self.replay(staggered=True)
        self.assertTrue(clock("02:00") <= times["notice"] <= clock("02:30"), shown)
        stops = h.events("would-stop")
        self.assertTrue(stops, shown)
        self.assertEqual({e["target"]["pid"] for e in stops}, {2001})
        flagged = {e["unit"] for e in h.events() if e["event"] in ("notice", "warn", "would-stop")}
        self.assertEqual(flagged, {unit}, flagged)
        self.assertTrue(all(u.growth is None for u in h.wd.units.values() if "jest" in u.root.command()))
        self.assertEqual(shown, {"notice": "02:17:30", "warn": "07:00:20", "would-stop": "07:01:45", "host": "07:00:20"})


if __name__ == "__main__":
    unittest.main()

import importlib.util
import json
import math
import os
from pathlib import Path
import random
import signal
import struct
import tempfile
from types import SimpleNamespace
import unittest

SOURCE = Path(__file__).resolve().parents[1] / "deploy/runaway-watch.py"
SPEC = importlib.util.spec_from_file_location("runaway_watch", SOURCE)
rw = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rw)

GB = rw.GB
UID = os.getuid()
USER = f"/user.slice/user-{UID}.slice/user@{UID}.service"
APP = f"{USER}/app.slice/herdr.service"
GATE = f"{USER}/gate.slice"


def scope(name):
    return f"{GATE}/{name}.scope"


class FakeHost:
    """A fake /proc, /sys/fs/cgroup, PSI and meminfo tree on disk, read by the real ProcFS."""

    def __init__(self, root: Path, total_gb=32):
        self.proc, self.cg = root / "proc", root / "cgroup"
        (self.proc / "pressure").mkdir(parents=True)
        (self.proc / "net").mkdir()
        (self.proc / "net/unix").write_text("Num       RefCount Protocol Flags    Type St Inode Path\n")
        self.cg.mkdir()
        self.total = int(total_gb * GB)
        self.disk_free = 50 * GB
        self.peers = {}
        self.fs = rw.ProcFS(self.proc, self.cg)
        self.fs.statvfs = lambda _path: SimpleNamespace(f_bavail=self.disk_free // 4096, f_frsize=4096,
                                                        f_blocks=200 * GB // 4096)
        self.fs.unix_peers = lambda: self.peers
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
        (directory / "net").mkdir(exist_ok=True)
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

    def remove(self, pid):
        directory = self.proc / str(pid)
        for path in sorted(directory.rglob("*"), key=lambda p: -len(p.parts)):
            path.unlink() if path.is_symlink() or path.is_file() else path.rmdir()
        directory.rmdir()
        del self.state[pid]

    def cgroup_memory(self, path, size, file_cache=0):
        directory = self.cg / path.lstrip("/")
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "memory.current").write_text(f"{int(size + file_cache)}\n")
        (directory / "memory.stat").write_text(f"anon {int(size)}\nfile {int(file_cache)}\nshmem 0\n")

    def socket(self, pid, fd, inode):
        os.symlink(f"socket:[{inode}]", self.proc / str(pid) / "fd" / str(fd))

    def tcp(self, pid, inode, remote_port):
        (self.proc / str(pid) / "net/tcp").write_text(
            "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
            f"   0: 0100007F:A1B2 0100007F:{remote_port:04X} 01 00000000:00000000 00:00000000 00000000  1000 0 {inode}\n")

    def unix(self, inode, path=""):
        with open(self.proc / "net/unix", "a") as stream:
            stream.write(f"0000000000000000: 00000002 00000000 00010000 0001 01 {inode} {path}\n")


class Harness:
    """A watchdog over a FakeHost, with a synchronous messenger and fake pidfds."""

    def __init__(self, test, cfg=None, total_gb=32):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        root = Path(self.dir.name)
        self.host = FakeHost(root, total_gb)
        self.gate_state = root / "gate-state"
        self.gate_state.mkdir()
        self.own_state = root / "own-state"
        self.logs, self.sent, self.signals, self.opened = [], [], [], []
        self.cfg = {**rw.DEFAULTS, "coordinator": "coord", **(cfg or {})}
        self.messenger = rw.Messenger("hc", self.log, runner=self.runner, threaded=False)
        self.signaller = rw.Signaller(self.host.fs, pidfd_open=self.pidfd_open, send=self.pidfd_send)
        self.wd = self.build()
        self.host.add(1, 0, "systemd", ["/sbin/init"], uid=0, cgroup="/init.scope")
        self.host.add(400, 1, "systemd", ["/usr/lib/systemd/systemd", "--user"], cgroup=f"{USER}/init.scope")
        self.host.add(500, 400, "herdr-core", ["herdr-core", "serve"], rss=0.2 * GB)

    def build(self):
        return rw.Watchdog(self.cfg, self.host.fs, self.messenger, self.signaller, self.log,
                           gate_state=self.gate_state, own_state=self.own_state, pid=99999)

    def log(self, event, **fields):
        self.logs.append({"event": event, **fields})

    def runner(self, argv, **_):
        self.sent.append((argv[2], argv[3]))
        return SimpleNamespace(returncode=0)

    def pidfd_open(self, pid):
        if pid not in self.host.state:
            raise ProcessLookupError(pid)
        self.opened.append(pid)
        return 1000 + pid

    def pidfd_send(self, fd, signum):
        pid = fd - 1000
        self.signals.append((pid, signum))
        if pid in self.host.state and signum in (signal.SIGSTOP, signal.SIGCONT):
            self.host.set(pid, state="T" if signum == signal.SIGSTOP else "S")

    def agent(self, pid, terminal, comm="claude", rss=0.6 * GB):
        self.host.add(pid, 500, comm, [comm, "--dangerously-skip-permissions"], rss=rss, env={"HC_TERMINAL_ID": terminal})

    def lease(self, name, pid, terminal, pool="heavy", slot=1, job="run", command="npm test", started=0.0):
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
            self.messenger.drain()
            t += step

    def events(self, kind=None, unit=None):
        return [e for e in self.wd.events if (kind is None or e["kind"] == kind) and (unit is None or e.get("unit") == unit)]


T0 = 1_800_000_000.0


class RedactionTest(unittest.TestCase):
    CASES = [
        ("curl -H 'Authorization: Bearer abcdef1234567890xyz' https://x", "abcdef1234567890xyz"),
        ("psql postgres://admin:hunter2@db.internal:5432/app", "hunter2"),
        ("node app.js --api-key sekrit-value-1", "sekrit-value-1"),
        ("node app.js --token=tok_live_98765", "tok_live_98765"),
        ("GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 npm publish", "ghp_abcdefghijklmnopqrstuvwxyz0123"),
        ("export AWS_ACCESS_KEY_ID=AKIAABCDEFGHIJKLMNOP", "AKIAABCDEFGHIJKLMNOP"),
        ("key in log AKIAABCDEFGHIJKLMNOP here", "AKIAABCDEFGHIJKLMNOP"),
        ("OPENAI sk-proj-abcdefghijklmnopqrstuv used", "sk-proj-abcdefghijklmnopqrstuv"),
        ("slack xoxb-123456789012-abcdefghij posted", "xoxb-123456789012-abcdefghij"),
        ('{"password": "pa ss word"}', "pa ss word"),
        ("session_id: 5f2c9a77", "5f2c9a77"),
        ("blob c2VjcmV0LXRoYXQtaXMtbG9uZy1lbm91Z2gtdG8tbWF0dGVy0Q== end", "c2VjcmV0LXRoYXQtaXMtbG9uZy1lbm91Z2gtdG8tbWF0dGVy0Q=="),
        ("hash 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "9f86d081884c7d659a2feaa0c55ad015"),
        ("cookie=SID=31d4d96e407aad42; Path=/", "31d4d96e407aad42"),
    ]
    KEPT = [
        "node /home/ubuntu/Software/telegram-control-runaway-watch/node_modules/.bin/jest --runInBand",
        "blender -b /home/ubuntu/renders/scene-2026-12-02.blend -o /tmp/out_####",
        "npx tsc --noEmit -p tsconfig.json",
    ]

    def test_secrets_are_redacted(self):
        for text, secret in self.CASES:
            with self.subTest(text=text):
                out = rw.redact(text)
                self.assertNotIn(secret, out)
                self.assertIn("[REDACTED]", out)

    def test_ordinary_commands_survive(self):
        for text in self.KEPT:
            self.assertEqual(rw.redact(text), text)


class EnvironTest(unittest.TestCase):
    def test_only_the_terminal_id_is_kept(self):
        h = Harness(self)
        h.host.add(700, 500, "node", ["node", "server.js"], rss=0.3 * GB,
                   env={"SECRET_TOKEN": "hunter2", "HC_TERMINAL_ID": "t7", "DATABASE_URL": "postgres://u:pw@x/db"})
        self.assertEqual(h.host.fs.terminal(700), "t7")
        h.wd.light_tick(T0)
        h.wd.full_tick(T0)
        h.wd.evaluate(T0)
        dump = json.dumps([h.logs, list(h.wd.events), [p.terminal for p in h.wd.procs.values()],
                           list(h.host.fs.cache.values())], default=str)
        self.assertNotIn("hunter2", dump)
        self.assertNotIn("DATABASE_URL", dump)
        self.assertEqual(h.wd.procs[700].terminal, "t7")

    def test_a_terminal_id_that_could_be_an_option_is_dropped(self):
        self.assertEqual(rw.terminal_from_environ(b"A=1\0HC_TERMINAL_ID=--force\0"), "")
        self.assertEqual(rw.terminal_from_environ(b"HC_TERMINAL_ID=t3\0B=2\0"), "t3")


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
        self.assertEqual(h.wd.units["scope:" + scope("run-r3001")].size, 2 * GB)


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


class BigButFineTest(unittest.TestCase):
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
        self.assertEqual([e for e in h.wd.events if e["kind"] in ("notice", "warn", "stop", "stop-action")], [])
        self.assertTrue(all(u.growth is None for u in h.wd.units.values()))

    def test_a_steady_leak_is_noticed_once_it_is_ten_percent_of_ram_with_an_hour_of_fit(self):
        for active in (True, False):
            h = Harness(self)
            h.agent(1000, "t1")
            update = leaky(h, 1500, "t1", 1.4, 1.0, T0)

            def before(t):
                update(t)
                if active:
                    h.host.set(1000, cpu=int(t - T0))  # the owner agent is working
            h.run(T0, T0 + 3 * 3600, before=before)
            notices = h.events("notice")
            self.assertEqual(len(notices), 1)
            # 3.2 GB (10% of 32 GB) is reached after 1.57 h; the fit has had its hour by then.
            self.assertAlmostEqual((notices[0]["t"] - T0) / 3600, 2.2 / 1.4, delta=0.02)
            # NOTICE goes to the owner only, unless the owner has been idle for 10 minutes.
            self.assertEqual([to for to, _ in h.sent], ["t1"] if active else ["t1", "coord"])


class PressureWithoutRunawayTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self, {"enforce_signals": True, "enforce_hold": True})
        h = self.h
        for pid, terminal in ((1000, "t1"), (1100, "t2"), (1200, "t3")):
            h.agent(pid, terminal)
            h.host.add(pid + 5, pid, "bash", ["/bin/bash", "-c", "gate run npm test"])
            h.host.add(pid + 10, pid + 5, "python3", ["python3", "/x/resource-gate.py", "run", "npm test"])
            h.host.add(pid + 11, pid + 10, "node", ["node", "jest"], rss=3 * GB, cgroup=scope(f"run-r{pid + 11}"))
            h.host.cgroup_memory(scope(f"run-r{pid + 11}"), 3 * GB)
            h.lease(f"heavy-{pid}", pid + 10, terminal)
        h.host.memory(1 * GB)  # 3% of RAM: STOP level
        h.host.pressure(full10=45, full60=25)

    def test_hold_is_set_and_nothing_is_killed_then_it_clears(self):
        h = self.h
        h.run(T0, T0 + 600, step=5)
        self.assertEqual(h.signals, [])
        self.assertEqual(h.events("stop-action"), [])
        holds = h.events("hold")
        self.assertEqual(len(holds), 1)
        self.assertTrue(holds[0]["enforced"])
        flag = json.loads((h.gate_state / rw.HOLD_NAME).read_text())
        self.assertEqual(flag["set_by"], "runaway-watch")
        self.assertGreater(flag["until"], T0 + 590)
        self.assertIn("No unit is a runaway right now", holds[0]["text"])
        self.assertIn("run-r1011", "".join(u.cgroup for u in h.wd.units.values()))
        coordinator = [text for to, text in h.sent if to == "coord"]
        self.assertEqual(len(coordinator), 1)
        self.assertIn("Units by size", coordinator[0])
        h.host.memory(12 * GB)
        h.host.pressure()
        h.run(T0 + 600, T0 + 900, step=5)
        self.assertEqual(len(h.events("hold-cleared")), 1)
        self.assertLess(h.events("hold-cleared")[0]["t"] - (T0 + 600), 130)
        self.assertFalse((h.gate_state / rw.HOLD_NAME).exists())

    def test_report_only_hold_writes_no_flag(self):
        h = Harness(self, {"enforce_hold": False})
        h.host.add(1311, 500, "node", ["node", "jest"], rss=3 * GB, env={"HC_TERMINAL_ID": "t1"})
        h.host.memory(1 * GB)
        h.run(T0, T0 + 120, step=5)
        self.assertEqual(len(h.events("hold")), 1)
        self.assertIn("WOULD hold", h.events("hold")[0]["text"])
        self.assertFalse((h.gate_state / rw.HOLD_NAME).exists())


class StopTest(unittest.TestCase):
    """A fast runaway in a gate scope on a host at the edge."""

    def build(self, cfg=None):
        h = Harness(self, cfg)
        h.agent(1000, "t1")
        h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "gate job render"])
        h.host.add(2000, 1005, "python3", ["python3", "/x/resource-gate.py", "run", "--pool", "job", "--name", "render"])
        h.lease("job-1", 2000, "t1", pool="job", job="render", command="blender -b scene.blend")
        jobs = h.gate_state / "jobs"
        jobs.mkdir()
        (jobs / "render.log").write_text("\n".join([f"frame {i} done" for i in range(30)]
                                                   + ["export API_TOKEN=abcdef0123456789 # oops"]) + "\n")
        self.update = leaky(h, 2001, "t1", 6.0, 4.0, T0, cgroup=scope("run-r2001"))
        self.total = h.host.total

        def before(t):
            self.update(t)
            size = h.host.state[2001]["rss"]
            h.host.memory(self.total - 22 * GB - size)  # crosses 5% of RAM about 50 min in
        self.before = before
        return h

    def test_report_only_would_stop_the_scope_and_sends_no_signal(self):
        h = self.build()
        h.run(T0, T0 + 3600, before=self.before)
        stops = h.events("stop-action")
        self.assertTrue(stops)
        self.assertEqual(stops[0]["targets"], [2001])
        self.assertFalse(stops[0]["enforced"])
        self.assertEqual(h.signals, [])
        self.assertEqual(h.opened, [])
        stop_text = [text for _, text in h.sent if "STOP" in text][0]
        self.assertIn("WOULD send SIGTERM to pid 2001", stop_text)
        self.assertIn("gate lease job-1 'render'", stop_text)

    def test_log_tail_goes_to_the_owner_only_and_is_redacted(self):
        h = self.build()
        h.run(T0, T0 + 3600, before=self.before)
        owner = [text for to, text in h.sent if to == "t1" and "STOP" in text]
        coordinator = [text for to, text in h.sent if to == "coord"]
        self.assertTrue(owner and coordinator)
        self.assertIn("Last lines of its log", owner[0])
        self.assertIn("frame 29 done", owner[0])
        self.assertNotIn("abcdef0123456789", owner[0])
        for text in coordinator:
            self.assertNotIn("Last lines of its log", text)
            self.assertNotIn("frame 29 done", text)

    def test_enforced_stop_terms_then_kills_through_the_pidfd(self):
        h = self.build({"enforce_signals": True})
        h.run(T0, T0 + 3600, before=self.before, step=5)
        self.assertIn((2001, signal.SIGTERM), h.signals)
        self.assertIn((2001, signal.SIGKILL), h.signals)
        self.assertNotIn(1000, [pid for pid, _ in h.signals])
        self.assertNotIn(2000, [pid for pid, _ in h.signals])

    def test_pid_reuse_aborts_the_signal(self):
        h = self.build({"enforce_signals": True})
        reused = []

        def before(t):
            self.before(t)
            if not reused and h.wd.host and h.wd.host.headroom < 0.05 * self.total + GB:
                reused.append(t)
        h.run(T0, T0 + 3600, step=5, before=before)
        h2 = self.build({"enforce_signals": True})
        h2.run(T0, reused[0] - 30, step=5, before=self.before)
        h2.host.set(2001, start=999999)  # after the last scan, the observed pid came to name another process
        h2.run(reused[0] - 30, T0 + 3600, step=5, before=self.before, full=False)
        self.assertTrue(h2.events("stop-action"))
        self.assertEqual(h2.signals, [])
        self.assertEqual(h2.events("stop-action")[0]["signalled"], [])

    def test_signaller_reverifies_start_time_and_cmdline(self):
        h = Harness(self)
        h.host.add(4000, 500, "node", ["node", "a.js"], start=111)
        observed = rw.P(pid=4000, start=111, cmdline=("node", "a.js"))
        self.assertIsNotNone(h.signaller.open_verified(observed))
        h.host.set(4000, start=222)
        self.assertIsNone(h.signaller.open_verified(observed))
        h.host.set(4000, start=111)
        h.host.set_cmdline(4000, ["node", "b.js"])
        self.assertIsNone(h.signaller.open_verified(observed))
        h.host.remove(4000)
        self.assertIsNone(h.signaller.open_verified(observed))
        self.assertEqual(h.signals, [])


class ProtectedTest(unittest.TestCase):
    def test_agents_their_shells_and_protected_names_are_never_selected(self):
        h = Harness(self, {"enforce_signals": True, "protected": ["important-daemon"]})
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
        signalled = {pid for pid, _ in h.signals}
        self.assertTrue(signalled)
        self.assertEqual(signalled, {1006})
        for unit in h.wd.units.values():
            for pid in unit.members:
                if pid in (1000, 1005, 1500, 500, 400):
                    self.assertIsNotNone(h.wd.protected(h.wd.procs[pid]), pid)
        unstoppable = [e for e in h.wd.events if e.get("key") == "stop:unstoppable"]
        self.assertTrue(unstoppable)  # the protected daemon is reported for a person instead

    def test_postgres_and_other_users_are_protected(self):
        h = Harness(self)
        pg = rw.P(pid=200, ppid=1, comm="postgres", uid=UID, cmdline=("/usr/lib/postgresql/16/bin/postgres",))
        other = rw.P(pid=300, ppid=1, comm="node", uid=UID + 1, cmdline=("node",))
        backend = rw.P(pid=201, ppid=200, comm="postgres", uid=UID, cmdline=("postgres: app app 127.0.0.1(5555) idle",))
        for p in (pg, other, backend):
            self.assertIsNotNone(h.wd.protected(p))


class DiskTest(unittest.TestCase):
    def build(self, cfg=None):
        h = Harness(self, {"enforce_signals": True, **(cfg or {})})
        h.agent(1000, "t1")
        h.host.add(1005, 1000, "bash", ["/bin/bash", "-c", "node dump.js"])
        h.host.add(1006, 1005, "node", ["node", "dump.js"], rss=0.3 * GB)
        os.symlink("/dev/shm/chrome-blob (deleted)", h.host.proc / "1006/fd/7")
        os.symlink("/home/ubuntu/work/out/big.bin", h.host.proc / "1006/fd/8")
        h.host.disk_free = 2 * GB

        def before(t):
            h.host.set(1006, wbytes=int((t - T0) * 50 * 2 ** 20))
        return h, before

    def test_a_process_talking_to_postgres_over_tcp_is_not_paused(self):
        h, before = self.build()
        h.host.socket(1006, 5, 4242)
        h.host.tcp(1006, 4242, 5432)
        h.run(T0, T0 + 120, before=before)
        refused = h.events("pause-refused")
        self.assertTrue(refused)
        self.assertIn("TCP connection on port 5432", refused[0]["why"])
        self.assertNotIn(signal.SIGSTOP, [s for _, s in h.signals])

    def test_a_process_connected_to_the_postgres_unix_socket_is_not_paused(self):
        h, before = self.build()
        h.host.socket(1006, 5, 555)
        h.host.unix(555, "")
        h.host.unix(999, "/var/run/postgresql/.s.PGSQL.5432")
        h.host.peers = {555: 999, 999: 555}
        h.run(T0, T0 + 120, before=before)
        refused = h.events("pause-refused")
        self.assertTrue(refused)
        self.assertIn("/var/run/postgresql/.s.PGSQL.5432", refused[0]["why"])
        self.assertEqual(h.signals, [])

    def test_unknown_unix_peers_fail_closed(self):
        h, before = self.build()
        h.host.socket(1006, 5, 555)
        h.host.unix(555, "")
        h.host.unix(999, "/run/postgresql/.s.PGSQL.5432")

        def broken():
            raise OSError("netlink unavailable")
        h.host.fs.unix_peers = broken
        h.run(T0, T0 + 120, before=before)
        self.assertIn("could not rule out", h.events("pause-refused")[0]["why"])
        self.assertEqual(h.signals, [])

    def test_writer_is_paused_with_resume_instructions_and_resumed_when_space_returns(self):
        h, before = self.build()
        h.run(T0, T0 + 120, before=before)
        self.assertEqual(h.signals, [(1006, signal.SIGSTOP)])
        text = [t for to, t in h.sent if to == "t1" and "SIGSTOP" in t][0]
        self.assertIn("kill -CONT 1006", text)
        self.assertIn("resumes it by itself", text)
        self.assertIn("/dev/shm/ (deleted files)", text)
        h.host.disk_free = 20 * GB
        h.run(T0 + 120, T0 + 180, before=before)
        self.assertEqual(h.signals[-1], (1006, signal.SIGCONT))
        self.assertEqual(json.loads((h.own_state / "paused.json").read_text()), [])

    def test_report_only_pause_says_how_it_would_resume(self):
        h, before = self.build({"enforce_signals": False})
        h.run(T0, T0 + 120, before=before)
        self.assertEqual(h.signals, [])
        text = [t for to, t in h.sent if to == "t1" and "SIGSTOP" in t][0]
        self.assertIn("WOULD pause pid 1006", text)
        self.assertIn("kill -CONT 1006", text)


class RepeatOffenderTest(unittest.TestCase):
    def test_second_stop_is_flagged_and_the_signature_gets_halved_thresholds(self):
        h = Harness(self)
        h.agent(1000, "t1")
        for round_, pid in enumerate((1600, 1700)):
            start = T0 + round_ * 4 * 3600
            update = leaky(h, pid, "t1", 8.0, 4.0, start, cmd=("python3", "train.py", "--epochs", "3"))

            def before(t, update=update, pid=pid):
                update(t)
                h.host.memory(h.host.total - 20 * GB - h.host.state[pid]["rss"])
            h.run(start, start + 3600, before=before)
            h.host.remove(pid)
        stops = h.events("stop-action")
        self.assertEqual([e["repeat"] for e in stops if e["repeat"]], [1, 2])
        repeat_text = [t for to, t in h.sent if "Repeat offender" in t]
        self.assertTrue(repeat_text)
        # A third run growing at 0.7 GB/h (under the 1 GB/h sustained threshold) now counts as growing.
        start = T0 + 9 * 3600
        update = leaky(h, 1800, "t1", 0.7, 2.0, start, cmd=("python3", "train.py", "--epochs", "5"))
        h.host.memory(12 * GB)
        h.run(start, start + 1800, before=update)
        unit = [u for u in h.wd.units.values() if u.root.pid == 1800][0]
        self.assertEqual(unit.factor, 0.5)
        self.assertEqual(unit.growth, "sustained growth")
        # Control: the same growth from another terminal is not growth.
        fresh = Harness(self)
        fresh.agent(1000, "t1")
        update = leaky(fresh, 1800, "t1", 0.7, 2.0, start, cmd=("python3", "train.py", "--epochs", "5"))
        fresh.run(start, start + 1800, before=update)
        self.assertIsNone([u for u in fresh.wd.units.values() if u.root.pid == 1800][0].growth)


class ConfigTest(unittest.TestCase):
    def write(self, data, mode=0o600):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        os.chmod(path, mode)
        return path

    def test_invalid_configs_fall_back_to_report_only_defaults(self):
        cases = {
            "bad type": {"enforce_signals": "yes"},
            "out of bounds": {"enforce_signals": True, "stop_headroom_pct": 0},
            "unknown key": {"enforce_signals": True, "enforce_everything": True},
            "bad coordinator": {"enforce_hold": True, "coordinator": "-rf"},
            "inconsistent": {"enforce_signals": True, "stop_disk_free_gb": 10, "resume_disk_free_gb": 5},
            "nan": '{"enforce_signals": true, "leak_r2": NaN}',
            "not json": "{enforce_signals: true",
            "not an object": "[1, 2]",
        }
        for name, data in cases.items():
            with self.subTest(name):
                cfg, problems = rw.load_config(self.write(data))
                self.assertTrue(problems)
                self.assertEqual(cfg, rw.DEFAULTS)
                self.assertFalse(cfg["enforce_signals"] or cfg["enforce_hold"])

    def test_writable_config_is_refused(self):
        cfg, problems = rw.load_config(self.write({"enforce_signals": True}, mode=0o666))
        self.assertIn("writable", problems[0])
        self.assertFalse(cfg["enforce_signals"])

    def test_valid_and_missing_configs(self):
        cfg, problems = rw.load_config(self.write({"enforce_hold": True, "coordinator": "akasha-master", "protected": ["x"]}))
        self.assertEqual(problems, [])
        self.assertTrue(cfg["enforce_hold"])
        self.assertEqual(cfg["coordinator"], "akasha-master")
        cfg, problems = rw.load_config(Path("/nonexistent/runaway-watch.json"))
        self.assertEqual((cfg, problems), (rw.DEFAULTS, []))

    def test_defaults_are_valid_and_report_only(self):
        self.assertEqual(rw.validate(dict(rw.DEFAULTS)), [])
        self.assertFalse(rw.DEFAULTS["enforce_signals"])
        self.assertFalse(rw.DEFAULTS["enforce_hold"])


class NetlinkParseTest(unittest.TestCase):
    def test_peer_attributes_are_read(self):
        def message(inode, peer):
            body = struct.pack("=BBBBIII", 1, 1, 1, 0, inode, 0, 0) + struct.pack("=HHI", 8, 2, peer)
            return struct.pack("=IHHII", 16 + len(body), 20, 2, 1, 0) + body
        done = struct.pack("=IHHII", 20, 3, 2, 1, 0) + b"\0\0\0\0"
        peers = rw.parse_unix_diag(message(555, 999) + message(999, 555) + done)
        self.assertEqual(peers, {555: 999, 999: 555, -1: -1})
        with self.assertRaises(OSError):
            rw.parse_unix_diag(struct.pack("=IHHII", 36, 2, 0, 1, 0) + b"\0" * 20)


class MessengerTest(unittest.TestCase):
    def test_failed_owner_send_falls_back_to_the_coordinator_without_the_tail(self):
        sent = []

        def runner(argv, **_):
            sent.append((argv[2], argv[3]))
            return SimpleNamespace(returncode=1 if argv[2] == "gone" else 0)
        messenger = rw.Messenger("hc", lambda *a, **k: None, runner=runner, threaded=False)
        messenger.send("gone", "hello", tail=lambda: ["secret tail line"], fallback=("coord", "hello"))
        messenger.drain()
        self.assertEqual(sent[0][0], "gone")
        self.assertIn("secret tail line", sent[0][1])
        self.assertEqual(sent[1], ("coord", "hello"))


def clock(hhmm: str) -> float:
    parts = [int(x) for x in hhmm.split(":")]
    return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)


def hhmmss(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


class OutageReplayTest(unittest.TestCase):
    """2026-12-02 mmc-bot (8 CPU, 32 GB, no swap), revision R1.

    Blender (gate job `render`, terminal t1) grows linearly from 0.4 GB at 00:12 to 9.7 GB at 07:08.
    Ordinary load: four agents (0.6 GB each), Herdr, postgres 1.3 GB, an ungated ts-node dev server
    3.0 GB, a steady gated tsc 2.4 GB from 05:40, and gated jest runs of 3.0 GB at 06:15, 3.5 GB at 06:35 and
    3.0 GB at 06:58 (admitted while the gate still saw 10% available; each ramps up, then jitters).
    Unattributed base memory is set so MemAvailable reaches ~0 at 07:08. Memory PSI follows headroom.
    """

    MIDNIGHT = T0
    START, END = clock("00:00"), clock("07:08:50")

    def test_replay(self):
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
            _, _, spid, start, plateau, ramp, _ = run
            if t < start:
                return None
            return plateau * min(1.0, (t - start) / ramp) + (jitter[spid] if t - start >= ramp else 0.0)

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

        unit = "scope:" + blender_scope
        times = {}
        for kind in ("notice", "warn"):
            hits = h.events(kind, unit)
            times[kind] = hits[0]["t"] - midnight if hits else None
        stops = h.events("stop-action")
        holds = h.events("hold")
        times["stop"] = stops[0]["t"] - midnight if stops else None
        times["hold"] = holds[0]["t"] - midnight if holds else None
        shown = {k: hhmmss(v) if v is not None else None for k, v in times.items()}
        print(f"\nreplay 2026-12-02 mmc-bot: {shown}")
        self.replay_times = shown

        # R1 windows.
        self.assertTrue(clock("02:00") <= times["notice"] <= clock("02:30"), shown)
        self.assertTrue(clock("06:55") <= times["warn"] < self.END, shown)
        self.assertTrue(times["warn"] <= times["stop"] < self.END, shown)
        self.assertTrue(clock("06:55") <= times["hold"] < self.END, shown)
        # The times this implementation produces for that trace.
        self.assertEqual(shown, {"notice": "02:17:30", "warn": "06:59:40", "stop": "07:00:00", "hold": "06:59:40"})
        # Only Blender is ever a stop target; never an agent, postgres, tsc, jest or the dev server.
        self.assertEqual({tuple(e["targets"]) for e in stops}, {(2001,)})
        self.assertTrue(all(not e["enforced"] for e in stops))
        self.assertEqual(h.signals, [])
        flagged = {e["unit"] for e in h.wd.events if e["kind"] in ("notice", "warn", "stop")}
        self.assertEqual(flagged, {unit}, flagged)
        # Owner t1 got the NOTICE with its job log; the coordinator got WARN and STOP without it.
        to_owner = [text for to, text in h.sent if to == "t1"]
        to_coordinator = [text for to, text in h.sent if to == "coord"]
        self.assertTrue(any("NOTICE" in text and "suspected leak" in text and "Fra:1203" in text for text in to_owner))
        self.assertTrue(any("STOP (report-only)" in text for text in to_coordinator))
        self.assertFalse(any("Fra:1203" in text for text in to_coordinator))


if __name__ == "__main__":
    unittest.main()

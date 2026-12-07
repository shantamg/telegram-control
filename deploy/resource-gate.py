#!/usr/bin/env python3
"""Admit heavy agent work only while this host has room, and say who holds it when it does not.

gate status                     host numbers, slot holders, waiters
gate run [--wait] [--local] CMD...
                                run CMD while holding a slot (one argument runs in a shell); a test run this
                                host cannot start now goes to a machine that qualifies and has a free slot
gate where CMD...               where `gate run CMD` would run now, and why; starts nothing
gate run --remote auto|M [--wait] [--time-limit MIN] CMD...
                                ship this worktree to another machine and run CMD there, sandboxed, in its gate
gate job NAME CMD...            start a long background job in a low-priority slot
gate check spawn [--on M] [--attempt-of ID]
                                exit 75 with the refusal when a new agent session would overload
gate metrics [--since 7d] [--json]
                                aggregates of this host's metrics log (no command text in it)
gate off [REASON] | gate on     kill switch for this host
gate hook                       Claude Code / Codex PreToolUse hook (reads the tool call on stdin)
gate install | gate uninstall   wire or unwire the hooks and the `gate` command on this host
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import functools
import hashlib
import hmac
import io
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "resource-gate"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "resource-gate"
OFF = CONFIG / "off"
REFUSED = 75
REMOTE_CHECK = "[ ! -x ~/.local/bin/gate ] || ~/.local/bin/gate check spawn"
LINUX = sys.platform.startswith("linux")
CPUS = os.cpu_count() or 1


def host_name() -> str:
    """The desk machine name (as `hc machine ls` names it) when this host has one, else the hostname."""
    try:
        return (HOME / ".config/desk/machine").read_text().strip() or socket.gethostname().split(".")[0]
    except OSError:
        return socket.gethostname().split(".")[0]


HOST = host_name()

# Pools of admission. `slots` None means no slot is taken; the host check alone decides.
# `cpu` False means the pool runs deprioritized, so CPU pressure does not block it.
POOLS = {
    "heavy": {"slots": "heavy_slots", "cpu": True},
    "narrow": {"slots": None, "cpu": True},
    "job": {"slots": "job_slots", "cpu": False},
    "spawn": {"slots": None, "cpu": True},
}
DEFAULTS = {
    "heavy_slots": 1 if CPUS <= 2 else 2,
    "job_slots": 1,
    "cpu_pressure_pct": 40.0,  # heavy and narrow runs: PSI `some avg10` at or above this refuses
    # A new agent session: PSI `some` over this window at or above this refuses. avg10 at 40% refused on
    # one-minute spikes (REPORT-2 section 2); to go back, set "spawn_pressure_window": "avg10" and
    # "spawn_pressure_pct": 40 in config.json.
    "spawn_pressure_window": "avg60",
    "spawn_pressure_pct": 60.0,
    # ...and PSI `some avg10` at or above this refuses too, so a sharp rise is refused within seconds, before
    # avg60 catches up (from idle to every task stalled: avg10 reaches 85% in about 20 s, avg60 60% in 56 s).
    "spawn_pressure_spike_pct": 85.0,
    "load_per_cpu": 1.5,
    "min_mem_available_pct": 10.0,
    "max_disk_used_pct": 90.0,
    "long_hold_minutes": 30,
    "remote_time_limit_minutes": 30,
    "remote_order": [],  # machines `gate run --remote auto` tries in turn; empty: the one with most free slots
    # "auto": `gate run` of a test run this host cannot admit at once goes to a machine that qualifies (placement);
    # "off": it waits or is refused here, as before placement.
    "placement": "auto",
    "remote_memory_max": "2G",  # systemd MemoryMax and TasksMax of a remote run on this host
    "remote_tasks_max": 512,
    "wait_poll_s": 5,  # how often `gate run --wait` looks again
    "stale_wait_s": 30,  # a waiter that has not looked for this long loses its place
}
# Set on the command a slot holder starts, as "<pool>-<slot>:<holder pid>"; a nested gate inside it runs directly.
NESTED = "GATE_LEASE"


def hc_command() -> str:
    """hc by its installed path; a Herdr terminal's PATH may lack ~/.local/bin."""
    installed = HOME / ".local/bin/hc"
    return str(installed) if os.access(installed, os.X_OK) else "hc"


def settings() -> dict:
    try:
        cfg = {**DEFAULTS, **json.loads((CONFIG / "config.json").read_text())}
    except (OSError, ValueError):
        return dict(DEFAULTS)
    poll, stale = cfg["wait_poll_s"], cfg["stale_wait_s"]
    def positive(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")
    if not (positive(poll) and positive(stale) and poll < stale):
        print(f"gate: wait_poll_s {poll!r} and stale_wait_s {stale!r} in {CONFIG / 'config.json'} must be positive "
              f"numbers with wait_poll_s below stale_wait_s; using {DEFAULTS['wait_poll_s']} and "
              f"{DEFAULTS['stale_wait_s']}.", file=sys.stderr)
        cfg["wait_poll_s"], cfg["stale_wait_s"] = DEFAULTS["wait_poll_s"], DEFAULTS["stale_wait_s"]
    for key in ("cpu_pressure_pct", "spawn_pressure_pct", "spawn_pressure_spike_pct"):
        if not (isinstance(cfg[key], (int, float)) and not isinstance(cfg[key], bool) and 0 < cfg[key] <= 100):
            print(f"gate: {key} {cfg[key]!r} in {CONFIG / 'config.json'} must be a number above 0 and at most 100; "
                  f"using {DEFAULTS[key]}.", file=sys.stderr)
            cfg[key] = DEFAULTS[key]
    if cfg["placement"] not in ("auto", "off"):
        print(f"gate: placement {cfg['placement']!r} in {CONFIG / 'config.json'} must be auto or off; using auto.",
              file=sys.stderr)
        cfg["placement"] = "auto"
    if cfg["spawn_pressure_window"] not in ("avg10", "avg60"):
        print(f"gate: spawn_pressure_window {cfg['spawn_pressure_window']!r} in {CONFIG / 'config.json'} must be "
              f"avg10 or avg60; using {DEFAULTS['spawn_pressure_window']}.", file=sys.stderr)
        cfg["spawn_pressure_window"] = DEFAULTS["spawn_pressure_window"]
    return cfg


# ---------------------------------------------------------------- host numbers

PSI_WINDOWS = ("avg10", "avg60", "avg300")
USER_CGROUP = Path(f"/sys/fs/cgroup/user.slice/user-{os.getuid()}.slice/user@{os.getuid()}.service")
# cpu.pressure of the agents (app.slice), of gated runs (gate.slice) and of the whole host.
PSI_FILES = {"agents": USER_CGROUP / "app.slice/cpu.pressure", "gate": USER_CGROUP / "gate.slice/cpu.pressure",
             "host": Path("/proc/pressure/cpu")}


def read_psi(path: Path) -> dict | None:
    """{"some": {"avg10": .., "avg60": .., "avg300": ..}, "full": {...}} from a pressure file, or None."""
    try:
        lines = path.read_text().splitlines()
        return {line.split()[0]: {key: float(value) for key, value in (item.split("=") for item in line.split()[1:])
                                  if key in PSI_WINDOWS} for line in lines if line.split()}
    except (OSError, ValueError, IndexError):
        return None


def cpu_pressure() -> tuple[dict, str] | None:
    """PSI `some` averages of the user's foreground work, else of the host, and which. Background jobs live
    in their own slice."""
    for scope in ("agents", "host"):
        psi = read_psi(PSI_FILES[scope])
        if psi and "some" in psi:
            return psi["some"], scope
    return None


def memory() -> tuple[float, float]:
    """Available memory as (percent, GB)."""
    if LINUX:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0])
        return 100 * info["MemAvailable"] / info["MemTotal"], info["MemAvailable"] / 2**20
    total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]))
    level = float(subprocess.check_output(["sysctl", "-n", "kern.memorystatus_level"]))
    return level, total * level / 100 / 2**30


def snapshot() -> dict:
    disk = shutil.disk_usage(HOME)
    pressure = cpu_pressure()
    mem_pct, mem_gb = memory()
    return {
        "host": HOST, "cpus": CPUS, "load1": round(os.getloadavg()[0], 2),
        "cpu_pressure_pct": pressure[0].get("avg10") if pressure else None,
        "cpu_pressure_avg60_pct": pressure[0].get("avg60") if pressure else None,
        "cpu_pressure_scope": pressure[1] if pressure else None,
        "mem_available_pct": round(mem_pct, 1), "mem_available_gb": round(mem_gb, 1),
        "disk_used_pct": round(100 * disk.used / disk.total, 1),
    }


def overloads(snap: dict, cfg: dict, pool: str) -> list[str]:
    reasons = []
    if POOLS[pool]["cpu"]:
        window, limit = ("avg10", cfg["cpu_pressure_pct"]) if pool != "spawn" else \
            (cfg["spawn_pressure_window"], cfg["spawn_pressure_pct"])
        pressure = snap["cpu_pressure_pct"] if window == "avg10" else snap["cpu_pressure_avg60_pct"]
        if pressure is not None:
            if pressure >= limit:
                over = "" if window == "avg10" else f" over {window[3:]} s"
                reasons.append(f"CPU pressure {pressure:.0f}%{over} (limit {limit:.0f}%)")
            elif pool == "spawn" and (snap["cpu_pressure_pct"] or 0) >= cfg["spawn_pressure_spike_pct"]:
                reasons.append(f"CPU pressure {snap['cpu_pressure_pct']:.0f}% "
                               f"(spike limit {cfg['spawn_pressure_spike_pct']:.0f}%)")
        elif snap["load1"] >= cfg["load_per_cpu"] * CPUS:
            reasons.append(f"load {snap['load1']} on {CPUS} CPUs (limit {cfg['load_per_cpu'] * CPUS:.0f})")
    if snap["mem_available_pct"] < cfg["min_mem_available_pct"]:
        reasons.append(f"memory {snap['mem_available_pct']:.0f}% available (limit {cfg['min_mem_available_pct']:.0f}%)")
    if snap["disk_used_pct"] >= cfg["max_disk_used_pct"]:
        reasons.append(f"disk {snap['disk_used_pct']:.0f}% used (limit {cfg['max_disk_used_pct']:.0f}%)")
    return reasons


def describe(snap: dict) -> str:
    pressure = ""
    if snap["cpu_pressure_pct"] is not None:
        pressure = f"CPU pressure {snap['cpu_pressure_pct']:.0f}% ({snap['cpu_pressure_scope']}), "
    return (f"{snap['host']}: {pressure}load {snap['load1']} on {snap['cpus']} CPUs, "
            f"{snap['mem_available_gb']} GB memory available ({snap['mem_available_pct']:.0f}%), "
            f"disk {snap['disk_used_pct']:.0f}% used")


# ---------------------------------------------------------------- leases

def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def leases() -> list[dict]:
    """Live leases. A lease whose process died is reclaimed here."""
    found = []
    for path in sorted(STATE.glob("*.json")):
        try:
            lease = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if alive(lease["pid"]):
            found.append(lease)
            continue
        try:
            if json.loads(path.read_text())["pid"] == lease["pid"]:
                path.unlink()
        except (OSError, ValueError, KeyError):
            pass
    return found


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    os.replace(staged, path)


def lease_record(pool: str, name: str, command: str, slot: int | None = None) -> dict:
    """A lease or wait marker. It holds the command's summary, never its text: see command_summary."""
    return {
        "pool": pool, "slot": slot, "pid": os.getpid(), "terminal": os.environ.get("HC_TERMINAL_ID", ""),
        "name": name, "command": command_summary(os.environ.get("GATE_REMOTE_COMMAND", command)), "cwd": os.getcwd(),
        "started": time.time(), "source": os.environ.get("GATE_SOURCE", ""),  # "host:worktree" of a --remote caller
    }


def take_slot(pool: str, slots: int, record: dict) -> int | None:
    """Hold one of the pool's slot locks. The kernel releases it when this process dies."""
    STATE.mkdir(parents=True, exist_ok=True)
    for slot in range(1, slots + 1):
        fd = os.open(STATE / f"{pool}-{slot}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            continue
        record["slot"] = slot
        write_json(STATE / f"{pool}-{slot}.json", record)
        return fd
    return None


def admit(pool: str, record: dict, cfg: dict) -> tuple[int | None, list[str]]:
    """Return (lock fd or -1 for slotless pools, refusal reasons)."""
    reasons = overloads(snapshot(), cfg, pool)
    if reasons:
        return None, reasons
    key = POOLS[pool]["slots"]
    reasons = queue_reasons(pool, record["pid"], cfg) if key else []
    if reasons:
        return None, reasons
    if key is None:
        if pool != "spawn":
            write_json(STATE / f"{pool}-{os.getpid()}.json", record)
        return -1, []
    fd = take_slot(pool, int(cfg[key]), record)
    if fd is None:
        return None, [f"all {cfg[key]} {pool} slots are in use"]
    return fd, []


def polling(pid: int, cfg: dict) -> bool:
    """A waiter touches its marker every poll; one that stopped (suspended, hung) must not hold the line."""
    try:
        return time.time() - (STATE / f"wait-{pid}.json").stat().st_mtime < float(cfg["stale_wait_s"])
    except OSError:
        return False


def queue_reasons(pool: str, pid: int, cfg: dict) -> list[str]:
    """Waiters are admitted oldest first, so a request is refused while anyone older waits for the pool."""
    waiting = sorted((lease for lease in leases() if lease["pool"] == f"wait:{pool}"
                      and (lease["pid"] == pid or polling(lease["pid"], cfg))),
                     key=lambda lease: (lease["started"], lease["pid"]))
    pids = [lease["pid"] for lease in waiting]
    ahead = pids.index(pid) if pid in pids else len(pids)
    if not ahead:
        return []
    return [f"{ahead} earlier {'request is' if ahead == 1 else 'requests are'} waiting for a {pool} slot"]


def held_by_ancestor() -> bool:
    """True when $GATE_LEASE names a lease that one of this process's ancestors still holds."""
    match = re.fullmatch(r"([a-z]+-\d+):(\d+)", os.environ.get(NESTED, ""))
    if not match:
        return False
    try:
        lease = json.loads((STATE / f"{match.group(1)}.json").read_text())
        out = subprocess.check_output(["ps", "-A", "-o", "pid=,ppid="], text=True, timeout=3)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    parent = {int(row[0]): int(row[1]) for row in (line.split() for line in out.splitlines()) if len(row) == 2}
    pid, seen = os.getppid(), set()
    while pid > 1 and pid not in seen:
        if pid == int(match.group(2)):
            return lease.get("pid") == pid
        seen.add(pid)
        pid = parent.get(pid, 0)
    return False


def is_long(lease: dict, cfg: dict) -> bool:
    return not lease["pool"].startswith("wait:") and time.time() - lease["started"] >= float(cfg["long_hold_minutes"]) * 60


def age(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s"
    minutes = int(seconds // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def holder_lines(held: list[dict], cfg: dict) -> list[str]:
    now = time.time()
    lines = []
    for lease in sorted(held, key=lambda item: (item["pool"], item.get("slot") or 0, item["started"])):
        slot = f"{lease['pool']}-{lease['slot']}" if lease.get("slot") else lease["pool"]
        who = lease["terminal"] or lease.get("source", "").split(":")[0] or f"pid {lease['pid']}"
        flag = "LONG" if is_long(lease, cfg) else ""
        lines.append(f"  {slot:<8} {who:<6} {lease['name'][:28]:<28} {age(now - lease['started']):>6} {flag:<4}  {lease['command'][:70]}")
    return lines


def long_note(held: list[dict], cfg: dict) -> str | None:
    long = [lease["terminal"] or f"pid {lease['pid']}" for lease in held if is_long(lease, cfg)]
    if not long:
        return None
    return f"LONG: held over {cfg['long_hold_minutes']}m (long_hold_minutes) by {', '.join(long)}; ask whether it is nearly done."


def busiest() -> list[str]:
    """Top CPU users, with their Herdr terminal or systemd unit when this account can see it. A process shows as
    its command_summary, never its arguments, which can hold a secret."""
    try:
        out = subprocess.check_output(["ps", "-A", "-o", "pid=,pcpu=,args="], text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and float(parts[1]) >= 30 and int(parts[0]) != os.getpid():
            rows.append((float(parts[1]), int(parts[0]), parts[2]))
    lines = []
    for cpu, pid, args in sorted(rows, reverse=True)[:5]:
        owner = ""
        if LINUX:
            try:
                env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                terminal = next((item[15:].decode() for item in env if item.startswith(b"HC_TERMINAL_ID=")), "")
                unit = Path(f"/proc/{pid}/cgroup").read_text().strip().rsplit("/", 1)[-1]
                owner = f"terminal {terminal}" if terminal else unit
            except OSError:
                owner = "another account"
        lines.append(f"  {cpu:5.0f}% pid {pid:<8} {owner:<28} {command_summary(args, fingerprint=False)}")
    return lines


def refusal(pool: str, reasons: list[str], command: str, cfg: dict) -> str:
    snap = snapshot()
    held = [lease for lease in leases() if lease["pid"] != os.getpid()]
    quoted = shlex.quote(command) if command else "'<command>'"
    lines = [f"gate: {pool} work refused on {HOST} because {'; '.join(reasons)}.",
             f"Host now: {describe(snap)}."]
    if held:
        lines += ["Slot holders (terminal, name, age, command):", *holder_lines(held, cfg)]
        note = long_note(held, cfg)
        if note:
            lines.append(note)
    top = busiest()
    if top:
        lines += ["Busiest processes:", *top]
    lines.append("Options:")
    if pool == "disk":
        lines.append("  1. Free space first: remove merged worktrees (git worktree remove <path>) or use the lovely-worker-fleet audit.")
    elif pool == "spawn":
        lines.append("  1. Wait until the host has room, then spawn:  gate wait spawn && <your spawn command>")
    else:
        lines.append(f"  1. Wait; it starts as soon as the host has room:  gate run --wait {quoted}")
        lines.append("  2. Run something narrower, such as one test file:  gate run 'npx jest path/to/one.test.ts'")
    long = {lease["terminal"] for lease in held if is_long(lease, cfg)}
    holders = sorted({lease["terminal"] for lease in held if lease["terminal"]}, key=lambda t: (t not in long, t))
    if holders:
        lines.append(f"  3. Ask a holder whether it is nearly done:  hc send {holders[0]} \"<question>\"")
    if pool in ("heavy", "narrow"):
        lines.append(f"  4. See why it was not placed on another machine:  gate where {quoted}")
    else:
        lines.append("  4. If your task may run on another host, check it first:  hc exec --on <machine> gate status")
    lines.append(f"Kill switch for an emergency, operator only:  gate off \"reason\"   (limits live in {CONFIG}/config.json)")
    return "\n".join(lines)


# ---------------------------------------------------------------- classifying commands

ANY = None
TOOLS = {
    "jest": ANY, "vitest": ANY, "mocha": ANY, "ava": ANY, "pytest": ANY, "tsc": ANY, "vue-tsc": ANY,
    "eslint": ANY, "webpack": ANY, "blender": ANY, "torchrun": ANY, "xcodebuild": ANY, "gradle": ANY,
    "gradlew": ANY, "make": ANY, "playwright": {"test"}, "cypress": {"run"}, "next": {"build", "lint"},
    "vite": {"build"}, "turbo": ANY, "nx": ANY, "cargo": {"build", "test", "check", "clippy", "bench"},
    "go": {"build", "test", "vet"}, "swift": {"build", "test"}, "pio": {"run", "test"},
    "platformio": {"run", "test"}, "docker": {"build"},
}
TEST_RUNNERS = {"jest", "vitest", "mocha", "ava", "pytest", "playwright"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn", "bun"}
HEAVY_SCRIPT = re.compile(r"(test|build|check|typecheck|type-check|tsc|lint|e2e|verify|ci)([:_-].*)?$")
INSTALL = {"install", "i", "ci", "add"}
RUNNERS = {"npx", "bunx", "pnpx"}
# Prefix commands that run the rest of the line, with the options that take a value.
PREFIXES = {
    "env": {"-u", "-C", "-S", "--unset", "--chdir"}, "time": set(), "nice": {"-n", "--adjustment"},
    "nohup": set(), "setsid": set(), "exec": {"-a"}, "command": set(), "caffeinate": {"-t", "-w"},
    "stdbuf": {"-i", "-o", "-e"}, "ionice": {"-c", "-n", "-p"}, "heavy.sh": set(),
    "timeout": {"-s", "-k", "--signal", "--kill-after"}, "gtimeout": {"-s", "-k"},
    "flock": {"-w", "-E", "--timeout", "--conflict-exit-code"},
}
SUBSTITUTION = re.compile(r"\$\(([^()]*)\)|`([^`]*)`")
TEST_FILE = re.compile(r"(\.(test|spec)\.[cm]?[jt]sx?$|__tests__/|(^|/)test_[^/]*\.py$|_test\.py$|\.py::)")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
OPERATORS = {"&&", "||", ";", "|", "&", ";;", "|&", "(", ")"}
GATE_WORDS = {"gate", "resource-gate.py"}


def words(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=True)
    except ValueError:
        return segment.split()


def skip_flags(argv: list[str], takes_value: set[str] = frozenset()) -> list[str]:
    while argv and argv[0].startswith("-"):
        argv = argv[2:] if argv[0] in takes_value else argv[1:]
    return argv


def strip_prefixes(argv: list[str]) -> list[str]:
    while argv:
        head = os.path.basename(argv[0]).lstrip("(")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
            argv = argv[1:]
        elif head in PREFIXES:
            argv = skip_flags(argv[1:], PREFIXES[head])
            if head in ("timeout", "gtimeout", "flock"):
                argv = argv[1:]
        elif re.fullmatch(r"python3?(\.\d+)?", head) and argv[1:2] == ["-m"]:
            argv = argv[2:]
        elif head in RUNNERS:
            argv = skip_flags(argv[1:])
        elif head in PACKAGE_MANAGERS and argv[1:2] in (["exec"], ["dlx"]):
            argv = skip_flags(argv[2:])
        else:
            return [head, *argv[1:]]
    return argv


def classify_argv(argv: list[str]) -> str | None:
    """Return 'heavy', 'narrow', 'job', 'spawn', 'gated', or None for light work."""
    argv = strip_prefixes(argv)
    if not argv:
        return None
    head, rest = argv[0], argv[1:]
    positional = [a for a in rest if not a.startswith("-")]
    if head in GATE_WORDS or head == "herdr-spawn":
        return "gated"
    if head in ("sh", "bash", "zsh"):
        flag = next((i for i, a in enumerate(rest) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)
        script = [a for a in rest[flag + 1:] if a != "--"][:1] if flag is not None else []
        return classify(script[0]) if script else None
    if head == "systemd-run":
        return "job"
    if head == "git" and "worktree" in rest and rest[rest.index("worktree") + 1:][:1] == ["add"]:
        return "disk"
    if head == "hc" and positional[:1] in (["run"], ["exec"]):
        return classify_hc(rest)
    if re.fullmatch(r"python3?(\.\d+)?", head):
        script = os.path.basename(positional[0]) if positional else ""
        return "heavy" if "train" in script else None
    if head in PACKAGE_MANAGERS:
        if not positional:
            return "heavy" if head in ("yarn", "bun") else None
        run_at = next((i for i, a in enumerate(positional) if a in ("run", "run-script")), None)
        verbs = positional[run_at + 1:run_at + 2] if run_at is not None else positional[:2]
        for verb in verbs:
            if verb in INSTALL:
                return "heavy"
            if HEAVY_SCRIPT.match(verb):
                return "narrow" if verb.startswith("test") and any(TEST_FILE.search(a) for a in rest) else "heavy"
        return None
    if head in TOOLS:
        verbs = TOOLS[head]
        if verbs is not ANY and not set(positional[:1]) & verbs:
            return None
        if head in TEST_RUNNERS and any(TEST_FILE.search(a) for a in rest):
            return "narrow"
        return "heavy"
    return None


def classify_hc(rest: list[str]) -> str | None:
    """`hc run TEMPLATE` starts an agent; `hc run|exec CMD` runs CMD in another terminal or host."""
    value_options = {"--on", "--name", "--cwd", "--label", "--env", "-e", "--space", "--tab"}
    rest = [part for arg in rest for part in (arg.split("=", 1) if arg.startswith("--") and "=" in arg else [arg])]
    positional, skip = [], False
    for arg in rest[1:]:
        if skip:
            skip = False
        elif arg in value_options:
            skip = True
        elif not arg.startswith("-"):
            positional.append(arg)
    if not positional:
        return None
    if rest[0] == "run" and positional[0] in templates():
        return "spawn"
    inner = classify(" ".join(positional) if len(positional) > 1 else positional[0])
    return "remote-heavy" if inner in ("heavy", "narrow", "job") else None


def templates() -> set[str]:
    directory = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "herdr-core/templates"
    return {"claude", "codex", *(path.stem for path in directory.glob("*.md"))}


def without_heredocs(command: str) -> list[str]:
    """The command's lines with heredoc bodies removed; a body is data, not commands."""
    lines, terminator = [], None
    for line in command.splitlines():
        if terminator is not None:
            if line.strip() == terminator:
                terminator = None
            continue
        heredoc = HEREDOC.search(line)
        if heredoc:
            terminator = heredoc.group(2)
        lines.append(line)
    return lines


def segments(command: str) -> list[list[str]]:
    """Split a shell command into simple commands, respecting quotes."""
    tokens = []
    for line in without_heredocs(command):
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = "#"
        try:
            tokens += [*lexer, ";"]
        except ValueError:
            tokens += [*line.split(), ";"]
    parts, current = [], []
    for token in tokens:
        if token in OPERATORS or set(token) <= set("&|;()"):
            parts.append(current)
            current = []
        else:
            current.append(token)
    return [part for part in [*parts, current] if part]


def classify(command: str) -> str | None:
    rank = {None: 0, "gated": 1, "narrow": 2, "heavy": 3, "disk": 3, "remote-heavy": 4, "job": 4, "spawn": 5}
    worst = None
    inner = [a or b for a, b in SUBSTITUTION.findall("\n".join(without_heredocs(command)))]
    for argv in [*segments(command), *(part for text in inner for part in segments(text))]:
        kind = classify_argv(argv)
        if rank[kind] > rank[worst]:
            worst = kind
    return worst


# ---------------------------------------------------------------- what a lease records of a command

# A secret can sit anywhere in a command line, so the gate stores no command text, only allowlisted words: the
# program, if it is installed here, and the common subcommands and flags below.
SUMMARY_WORDS = frozenset({
    "test", "run", "build", "install", "ci", "lint", "check", "fmt", "typecheck", "start", "dev", "serve", "push",
    "pull", "fetch", "clone", "status", "diff", "log", "-m", "-p", "-k", "-x", "unittest", "pytest", "jest",
    "vitest", "tsc",
})
SUMMARY_PROGRAM = re.compile(r"[a-z][a-z0-9._+-]{0,30}")
# Wrappers the summary looks through: (options that take a value, options that do not). Any other option of a
# wrapper makes the summary "?", because its value could be taken for the program.
WRAPPERS = {
    "env": ({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}, {"-i", "-0", "--ignore-environment", "--null"}),
    "sudo": ({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "--user", "--group", "--chdir", "--prompt",
              "--close-from", "--host", "--role", "--type", "--other-user"},
             {"-E", "-H", "-n", "-S", "-i", "-s", "-k", "-b", "-P", "--preserve-env", "--set-home",
              "--non-interactive", "--stdin", "--login", "--shell", "--background"}),
    "nice": ({"-n", "--adjustment"}, set()),
    "time": (set(), {"-p", "-v", "--portability", "--verbose"}),
    "nohup": (set(), set()),
    "setsid": (set(), {"-f", "-w", "--fork", "--wait"}),
    "exec": ({"-a"}, {"-c", "-l"}),
    "command": (set(), {"-p"}),
    "caffeinate": ({"-t", "-w"}, {"-d", "-i", "-m", "-s", "-u"}),
    "stdbuf": ({"-i", "-o", "-e", "--input", "--output", "--error"}, set()),
    "ionice": ({"-c", "-n", "-p", "--class", "--classdata"}, {"-t"}),
    "timeout": ({"-s", "-k", "--signal", "--kill-after"}, {"--foreground", "--preserve-status", "-v", "--verbose"}),
    "gtimeout": ({"-s", "-k", "--signal", "--kill-after"}, {"--foreground", "--preserve-status", "-v", "--verbose"}),
    "flock": ({"-w", "-E", "--timeout", "--conflict-exit-code"},
              {"-x", "-s", "-n", "-o", "-u", "-e", "--exclusive", "--shared", "--nonblock", "--close", "--unlock"}),
    "heavy.sh": (set(), set()),
}
# Commands that change the shell, not run work; a segment starting with one is skipped
SUMMARY_SKIPPED = {"cd", "pushd", "popd", "export", "source", ".", "set", "unset", "shopt", "umask", "ulimit"}


def without_substitutions(text: str) -> str:
    """The text with each outermost $(…) and `…` replaced by `_`, in one pass; one never closed runs to the end."""
    out, i, depth = [], 0, 0
    while i < len(text):
        if text.startswith("$(", i):
            if not depth:
                out.append("_")
            depth, i = depth + 1, i + 2
        elif depth:
            depth += {"(": 1, ")": -1}.get(text[i], 0)
            i += 1
        elif text[i] == "`":
            end = text.find("`", i + 1)
            out.append("_")
            i = len(text) if end < 0 else end + 1
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def unwrap(argv: list[str]) -> list[str] | None:
    """argv without leading NAME=value words and wrappers; None when a wrapper has an option the gate does not know."""
    while argv:
        head = os.path.basename(argv[0])
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
            argv = argv[1:]
            continue
        if head not in WRAPPERS:
            return argv
        valued, plain = WRAPPERS[head]
        argv = argv[1:]
        while argv and argv[0].startswith("-") and argv[0] != "-":
            option = argv[0]
            if option == "--":
                argv = argv[1:]
                break
            if option in valued:
                argv = argv[2:]
            elif option in plain or option.split("=", 1)[0] in valued | plain or option[:2] in valued \
                    or (head == "nice" and re.fullmatch(r"-\d+", option)):
                argv = argv[1:]
            else:
                return None
        if head in ("timeout", "gtimeout", "flock"):
            argv = argv[1:]
    return argv


def summary_key() -> bytes | None:
    """This machine's random key for the summary's fingerprint, created mode 0600 on first use; None if unwritable."""
    path = STATE / "summary.key"
    try:
        key = path.read_bytes()
        if len(key) == 32:
            return key
    except FileNotFoundError:
        pass
    except OSError:
        return None
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        fd, staged = tempfile.mkstemp(prefix=".summary.key.", dir=STATE)  # mode 0600
        with os.fdopen(fd, "wb") as stream:
            stream.write(os.urandom(32))
        staged = Path(staged)
        try:
            os.link(staged, path)  # the first writer wins; no reader sees a partial key
        except FileExistsError:
            pass
        finally:
            staged.unlink()
        key = path.read_bytes()
    except OSError:
        return None
    return key if len(key) == 32 else None


def command_fingerprint(command: str) -> str | None:
    """The first 10 hex digits of the HMAC-SHA256 of the line under this machine's summary_key."""
    key = summary_key()
    return hmac.new(key, command.encode("utf-8", "surrogateescape"), "sha256").hexdigest()[:10] if key else None


def command_summary(command: str, fingerprint: bool = True) -> str:
    """What a lease shows of a command: the program, up to three allowlisted words, and a fingerprint of the
    whole line, `npm run test fp:0123456789`. The program is kept only if it is installed here (`shutil.which`)
    and its basename matches SUMMARY_PROGRAM, else it is `?`. Leading NAME=value words, wrappers (env, sudo,
    nice, timeout N, ...) and segments such as `cd x` are skipped; a wrapper option the gate does not know gives
    `?`. Words are kept only from SUMMARY_WORDS; `bash -c SCRIPT` keeps `-c` and the script's own summary words;
    echo and printf keep none. The
    fingerprint is the HMAC-SHA256 of the line under this machine's summary_key, first 10 hex digits."""
    fp = command_fingerprint(command) if fingerprint else None
    digest = [f"fp:{fp}"] if fp else []
    for argv in segments(without_substitutions(command)):
        argv = unwrap(argv)
        if argv is None:
            return " ".join(["?", *digest])
        if not argv or os.path.basename(argv[0]) in SUMMARY_SKIPPED:
            continue
        program = os.path.basename(argv[0])
        if not (SUMMARY_PROGRAM.fullmatch(program) and shutil.which(argv[0])):
            return " ".join(["?", *digest])
        kept = [program]
        flag = next((i for i, a in enumerate(argv) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)
        if program in ("sh", "bash", "zsh", "dash") and flag:
            script = [a for a in argv[flag + 1:] if a != "--"][:1]
            inner = command_summary(script[0], fingerprint=False).split() if script else []
            kept += ["-c", *(word for word in inner if word != "?")][:4]
        elif program not in ("echo", "printf"):
            for word in argv[1:]:
                if len(kept) == 4:
                    break
                if word in SUMMARY_WORDS and word not in kept:
                    kept.append(word)
        return " ".join([*kept, *digest])
    return " ".join(digest)


def target_host(command: str) -> str | None:
    argv = words(command)
    for index, arg in enumerate(argv):
        if arg.startswith("--on="):
            return arg[5:]
        if arg == "--on" and index + 1 < len(argv):
            return argv[index + 1]
    return None


# ---------------------------------------------------------------- hook

def deny(reason: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
    }}))


def hook() -> int:
    if OFF.exists():
        return 0
    try:
        call = json.load(sys.stdin)
        command = call.get("tool_input", {}).get("command")
    except ValueError:
        return 0
    if not isinstance(command, str):
        return 0
    kind = classify(command)
    if kind in (None, "gated"):
        return 0
    cfg = settings()
    quoted = shlex.quote(command)
    if kind == "spawn":
        machine = target_host(command)
        if machine:
            check = subprocess.run([hc_command(), "exec", "--on", machine, REMOTE_CHECK],
                                   capture_output=True, text=True, timeout=20)
            if check.returncode == REFUSED:
                deny(check.stdout + check.stderr)
            return 0
        reasons = overloads(snapshot(), cfg, "spawn")
        if reasons:
            deny(refusal("spawn", reasons, command, cfg))
        return 0
    if kind == "disk":
        reasons = [r for r in overloads(snapshot(), cfg, "job") if r.startswith("disk")]
        if reasons:
            deny(refusal("disk", reasons, command, cfg))
        return 0
    if kind == "remote-heavy":
        deny("gate: this runs heavy work in another terminal or host, outside that host's gate. "
             "Put `gate run` inside the quoted command, for example:\n"
             "  hc exec --on <machine> \"gate run 'npm test'\"\n"
             "gate run refuses with the host's numbers and slot holders when that host is busy.")
        return 0
    if kind == "job":
        deny("gate: start long background jobs through the gate instead of systemd-run or nohup, so they hold "
             "the background slot, run at low CPU priority, and show in `gate status`. Pass only the job's own "
             "command, without systemd-run:\n  gate job <short-name> '<job command>'\n"
             "gate job creates the systemd unit itself and prints how to follow and stop it.")
        return 0
    pool = "narrow" if kind == "narrow" else "heavy"
    reasons = overloads(snapshot(), cfg, pool)
    if pool == "heavy" and not reasons and len(leases_in("heavy")) >= int(cfg["heavy_slots"]):
        reasons = [f"all {cfg['heavy_slots']} heavy slots are in use"]
    if pool == "heavy" and not reasons:
        reasons = queue_reasons("heavy", os.getpid(), cfg)
    if reasons:
        deny(refusal(pool, reasons, command, cfg))
    else:
        deny(f"gate: this is {pool} work on {HOST}. Run it through the gate, which holds a slot while it runs "
             f"and shows it to other agents:\n  gate run {quoted}\nThere is room now, so it starts immediately.")
    return 0


def leases_in(pool: str) -> list[dict]:
    return [lease for lease in leases() if lease["pool"] == pool]


# ---------------------------------------------------------------- run, wait, job

def command_argv(command: list[str]) -> list[str]:
    shell = os.environ.get("SHELL") or "/bin/sh"
    if len(command) == 1 and re.search(r"[\s;&|<>$`*?(){}]", command[0]):
        return [shell, "-c", command[0]]
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", command[0]):
        return [shell, "-c", shlex.join(command)]
    return command


def run(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        sys.exit("gate run: give a command")
    if args.net and not args.remote:
        print("gate: --net is for --remote, which refuses it; a local run already has the network, so drop --net.",
              file=sys.stderr)
        return 1
    if args.remote:
        return run_remote(args, command)
    argv = command_argv(command)
    text = command[0] if len(command) == 1 else shlex.join(command)
    run_id = os.environ.pop("GATE_RUN_ID", None) or new_run_id()
    if held_by_ancestor():
        os.execvp(argv[0], argv)
    pool = args.pool or ("narrow" if classify(text) == "narrow" else "heavy")
    fp = command_fingerprint(os.environ.get("GATE_REMOTE_COMMAND", text))
    if OFF.exists():
        log_admit_off(pool, run_id, fp)
        os.execvp(argv[0], argv)
    cfg = settings()
    name = args.name or os.path.basename(os.getcwd())
    record = {**lease_record(pool, name, text), "run_id": run_id}
    marker = STATE / f"wait-{record['pid']}.json"
    since = os.environ.pop("GATE_WAIT_SINCE", None)
    try:
        if since and json.loads(marker.read_text())["started"] == float(since):
            record["started"] = float(since)
    except (OSError, ValueError, KeyError):
        pass
    fd, reasons = admit(pool, record, cfg)
    # A remote run's own slot (GATE_REMOTE_COMMAND) is never placed again.
    placing = pool == "heavy" and not getattr(args, "local", False) and cfg["placement"] == "auto" and "GATE_REMOTE_COMMAND" not in os.environ
    if fd is None and placing:
        code = place_run(args, command, text, record, reasons)
        if code is not None:
            return code
        fd, reasons = admit(pool, record, cfg)
    elif placing:
        log_place(run_id, {"decision": "local", "why": "local_free"}, [], "none")
    if fd is None and not args.wait:
        log_admit(pool, "refused", record, reasons, cfg, fp)
        print(refusal(pool, reasons, text, cfg), file=sys.stderr)
        return REFUSED
    if fd is None:
        fd = wait_for(pool, record, cfg, reasons, args.max_wait, text)
        if fd is None:
            log_admit(pool, "gave_up", record, reasons, cfg, fp)
            return REFUSED
    log_admit(pool, "admitted", record, reasons, cfg, fp)
    marker.unlink(missing_ok=True)
    env = {**os.environ, NESTED: f"{pool}-{record['slot']}:{record['pid']}"} if record["slot"] else None
    started = time.time()
    child = subprocess.Popen(low_priority(argv), env=env, preexec_fn=None if LINUX else lambda: os.nice(10))
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: child.send_signal(number))
    watch = ScopeWatch(child.pid)
    _pid, status, rusage = os.wait4(child.pid, 0)
    child.returncode = code = os.waitstatus_to_exitcode(status)
    code = 128 - code if code < 0 else code
    if "GATE_REMOTE_COMMAND" not in os.environ:  # a remote run's own runner logs its end, with its unit's numbers
        log_event("end", run_id=run_id, placement="local", exit=code, run_s=round(time.time() - started, 1),
                  **watch.result(rusage))
    for path in (STATE / f"{pool}-{record['pid']}.json", *STATE.glob(f"{pool}-*.json")):
        try:
            if json.loads(path.read_text()).get("pid") == record["pid"]:
                path.unlink()
        except (OSError, ValueError):
            pass
    return code


# Heavy work runs below the agents and Herdr, so they keep the CPU under contention.
SLICES = {"gate.slice": 20, "gate-background.slice": 10}
SLICE_DIR = HOME / ".config/systemd/user"


def low_priority(argv: list[str]) -> list[str]:
    """On Linux, run argv in a transient scope under gate.slice (low CPU weight) when the user manager allows it."""
    if not LINUX or not shutil.which("systemd-run") or not (SLICE_DIR / "gate.slice").is_file():
        return argv
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--slice=gate.slice"]
    probe = subprocess.run([*scope, "true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
    return [*scope, "--", *argv] if probe.returncode == 0 else argv


def install_slices() -> list[str]:
    if not LINUX or not shutil.which("systemctl"):
        return []
    SLICE_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    for name, weight in SLICES.items():
        text = (f"[Unit]\nDescription=Heavy agent work admitted by gate (low CPU priority)\n\n"
                f"[Slice]\nCPUWeight={weight}\nIOWeight={weight}\n")
        path = SLICE_DIR / name
        if not path.is_file() or path.read_text() != text:
            path.write_text(text)
            written.append(str(path))
    if written:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    return written


def wait_for(pool: str, record: dict, cfg: dict, reasons: list[str], max_wait: float | None,
             command: str) -> int | None:
    marker = STATE / f"wait-{os.getpid()}.json"
    write_json(marker, {**record, "pool": f"wait:{pool}"})
    print(f"gate: waiting on {HOST} because {'; '.join(reasons)}. `gate status` shows the queue.", file=sys.stderr)
    deadline = time.time() + max_wait if max_wait else None
    last_note = time.time()
    loaded = installed_version()
    try:
        while deadline is None or time.time() < deadline:
            time.sleep(float(cfg["wait_poll_s"]))
            if loaded and installed_version() != loaded:
                # A gate update while queued: continue on the installed code, as the same waiter.
                print("gate: the gate was updated while waiting; continuing on the new version.", file=sys.stderr)
                os.environ["GATE_WAIT_SINCE"] = repr(record["started"])
                os.environ["GATE_RUN_ID"] = record["run_id"]
                os.execv(sys.executable, [sys.executable, str(INSTALLED), *sys.argv[1:]])
            marker.touch()  # heartbeat: a stopped waiter stops touching and loses its place (queue_reasons)
            fd, reasons = admit(pool, record, cfg)
            if fd is not None:
                print(f"gate: admitted after {age(time.time() - record['started'])}.", file=sys.stderr)
                return fd
            if time.time() - last_note >= 60:
                print(f"gate: still waiting: {'; '.join(reasons)}", file=sys.stderr)
                last_note = time.time()
        print(refusal(pool, reasons, command, cfg), file=sys.stderr)
        return None
    finally:
        marker.unlink(missing_ok=True)


def installed_version() -> tuple[int, int] | None:
    """Identity of the installed gate, when this process runs that file; None otherwise (tests, checkouts)."""
    try:
        if Path(__file__).resolve() != INSTALLED.resolve():
            return None
        info = INSTALLED.stat()
        return info.st_mtime_ns, info.st_size
    except OSError:
        return None


def wait_spawn(args: argparse.Namespace) -> int:
    cfg = settings()
    while not OFF.exists():
        reasons = overloads(snapshot(), cfg, "spawn")
        if not reasons:
            return 0
        time.sleep(10)
    return 0


def attempt_of(args: argparse.Namespace) -> str | None:
    if args.attempt_of is not None and not ATTEMPT_ID.fullmatch(args.attempt_of):
        sys.exit("gate: --attempt-of takes an ID of letters, digits, . _ : - (up to 64), the same on each retry")
    return args.attempt_of


def check_spawn(args: argparse.Namespace) -> int:
    """`started` in its spawn event means the check let the start go ahead. --on checks that host's gate,
    which logs it there (without --attempt-of, which an older gate there would reject)."""
    if args.on:
        return subprocess.run([hc_command(), "exec", "--on", args.on, REMOTE_CHECK]).returncode
    attempt = attempt_of(args)
    if OFF.exists():
        log_spawn("off", attempt)
        return 0
    cfg = settings()
    snap = snapshot()
    reasons = overloads(snap, cfg, "spawn")
    if reasons:
        print(refusal("spawn", reasons, "", cfg), flush=True)
    log_spawn(spawn_refusal_outcome(reasons) if reasons else "started", attempt, snap)
    return REFUSED if reasons else 0


def launch_spawn(args: argparse.Namespace) -> int:
    """Serialize local capacity checks through the end of terminal startup. Logs one spawn event per call."""
    attempt = attempt_of(args)
    problem = ("give a terminal name with letters, numbers, hyphens or underscores"
               if not re.fullmatch(r"[a-z0-9_-]{1,32}", args.name) or args.name.startswith("-") else
               "give an absolute working directory" if not Path(args.cwd).is_absolute() else
               "the task must not begin with an option" if args.task.startswith("-") else "")
    if problem:
        log_spawn("error", attempt)
        sys.exit(f"gate launch-spawn: {problem}")
    argv = [hc_command(), "run", "--bg", "--json", "--name", args.name, "--cwd", args.cwd,
            "--label", f"spawned-by={os.environ.get('HC_TERMINAL_ID') or 'cli'}",
            "--outlive-parent" if args.outlive_parent else "--no-parent", args.agent, args.task]
    code, outcome, snap = start_under_lock(argv)
    log_spawn(outcome, attempt, snap)  # after the start lock is released: the metrics never hold up another start
    return code


def start_under_lock(argv: list[str]) -> tuple[int, str, dict | None]:
    """(exit code, spawn outcome, host snapshot) of one launch, holding the start lock only while it runs."""
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "spawn.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"gate: another terminal is starting on {HOST}; retry after it starts.", file=sys.stderr)
            return REFUSED, "start_lock", None
        if OFF.exists():
            print(f"gate: resource admission is off on {HOST}; restore it before starting a worker.",
                  file=sys.stderr)
            return REFUSED, "off", None
        cfg = settings()
        snap = snapshot()
        reasons = overloads(snap, cfg, "spawn")
        if reasons:
            print(refusal("spawn", reasons, "", cfg), file=sys.stderr)
            return REFUSED, spawn_refusal_outcome(reasons), snap
        try:
            code = subprocess.run(argv, timeout=150).returncode
        except subprocess.TimeoutExpired:
            print(f"gate: launch timed out on {HOST}; check Herdr for the terminal before retrying.",
                  file=sys.stderr)
            return 124, "launch_timeout", snap
        code = 128 - code if code < 0 else code
        return code, "started" if code == 0 else "error", snap


def job(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", args.name) or not command:
        sys.exit("gate job: give a short name (letters, digits, . _ -) and a command")
    if held_by_ancestor():
        argv = command_argv(command)
        os.execvp(argv[0], argv)
    inner = [sys.executable, str(Path(__file__).resolve()), "run", "--wait", "--pool", "job", "--name", args.name, "--", *command]
    if LINUX and shutil.which("systemd-run"):
        unit = f"gate-job-{args.name}"
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--same-dir", f"--unit={unit}",
                        f"--description=gate job {args.name}",  # the default, the command line, goes to the journal
                        "--slice=gate-background.slice",
                        "-p", "Nice=10", f"--setenv=HC_TERMINAL_ID={os.environ.get('HC_TERMINAL_ID', '')}",
                        "--", *inner], check=True)
        print(f"Started {unit} in gate-background.slice (low CPU weight). It waits for the background slot.\n"
              f"Follow:  journalctl --user -u {unit} -f\nStop:    systemctl --user stop {unit}")
        return 0
    log = STATE / "jobs" / f"{args.name}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as stream:
        process = subprocess.Popen(["nice", "-n", "10", *inner], stdout=stream, stderr=stream,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    print(f"Started job {args.name} (pid {process.pid}) at low priority. It waits for the background slot.\n"
          f"Follow:  tail -f {log}\nStop:    kill {process.pid}")
    return 0


def status(args: argparse.Namespace) -> int:
    cfg = settings()
    snap = snapshot()
    held = leases()
    if args.json:
        now = time.time()
        held = [{**lease, "age_s": round(now - lease["started"]), "long": is_long(lease, cfg)} for lease in held]
        print(json.dumps({**snap, "off": OFF.exists(), "limits": cfg, "leases": held,
                          "overloaded": overloads(snap, cfg, "heavy"),
                          "spawn_overloaded": overloads(snap, cfg, "spawn")}, indent=2))
        return 0
    print(describe(snap) + ".")
    if OFF.exists():
        print(f"Gate is OFF: {OFF.read_text().strip() or 'no reason given'}  (turn on: gate on)")
    reasons = overloads(snap, cfg, "heavy")
    print("Overloaded: " + "; ".join(reasons) if reasons else "Room for new work.")
    used = {pool: len([l for l in held if l["pool"] == pool]) for pool in ("heavy", "job")}
    print(f"Heavy slots {used['heavy']}/{cfg['heavy_slots']}, background slots {used['job']}/{cfg['job_slots']}.")
    if held:
        print("Leases (slot, terminal, name, age, command):")
        print("\n".join(holder_lines(held, cfg)))
        note = long_note(held, cfg)
        if note:
            print(note + "  hc send <terminal> \"<question>\"")
    return 0


def switch(args: argparse.Namespace) -> int:
    if args.action == "off":
        CONFIG.mkdir(parents=True, exist_ok=True)
        OFF.write_text(f"{' '.join(args.reason) or 'no reason given'} ({time.strftime('%Y-%m-%d %H:%M')})\n")
        print(f"Gate is off on {HOST}. Heavy work runs unchecked until `gate on`.")
    else:
        OFF.unlink(missing_ok=True)
        print(f"Gate is on on {HOST}.")
    return 0


# ---------------------------------------------------------------- remote runs

# `gate run --remote` ships this worktree to another machine and runs the command there,
# inside that host's gate and a sandbox. Both sides need the installed v2 protocol.
REMOTE_REPOS = ["workflow-desks", "telegram-control", "resource-guard", "herdr-flow", "limits-dashboard"]
REMOTE_DIR = HOME / ".cache/gate-remote-v2"
REMOTE_PATH = "/usr/local/bin:/usr/bin:/bin"
REMOTE_SWEEP_S = 2 * 3600
REMOTE_MAX_WAIT_S = 3600
# Every poll touches the run's heartbeat; a runner whose caller has not polled for this long stops and cleans up.
HEARTBEAT_S = 60
UPLOAD_CHUNK = 6 << 20
REMOTE_TREE_BYTES = 64 << 20
REMOTE_EXPANDED_BYTES = 256 << 20
REMOTE_TREE_FILES = 50_000
REMOTE_MAX_STAGED = 16
REMOTE_SPEC_BYTES = 16 << 10
REMOTE_MAX_RUN_S = 4 * 3600
REMOTE_WORKSPACE_BYTES = 768 << 20
REMOTE_TMP = Path("/tmp")
REMOTE_JOB_ROOT = REMOTE_TMP / ".gate"
REMOTE_LOG_BYTES = 8 << 20
REMOTE_OUTPUT_EXCEEDED = 125
# Tests that ask git about their checkout get a one-commit repo of the shipped tree (its HEAD is not the caller's).
SNAPSHOT = """
set -eu
mkdir -p "$1/home" "$1/tree"
if ! (cp -RP "$1/input/." "$1/tree" && cd "$1/tree" && git init -q && git add -A &&
      git -c user.name=gate -c user.email=gate@localhost commit -q --allow-empty --no-verify -m "gate run --remote snapshot"); then
    echo 'gate: could not initialize the size-limited remote workspace' >&2
    exit 1
fi
cd "$1/tree/$2"
exec /bin/sh -c "$3"
"""

RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{8}")
# Only these /etc entries are visible in the sandbox; /etc also holds service credentials.
SANDBOX_ETC = ["passwd", "group", "hosts", "resolv.conf", "nsswitch.conf", "localtime", "ssl", "ca-certificates",
               "alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "os-release", "mime.types"]


def hc_exec(machine: str, argv: list[str], stdin: bytes | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    command = [hc_command(), "exec", "--on", machine, "--timeout", str(timeout), *(["-i"] if stdin is not None else []), "--", *argv]
    try:
        return subprocess.run(command, input=stdin, capture_output=True, timeout=timeout + 30,
                              stdin=None if stdin is not None else subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(command, 255, b"", str(exc).encode())


def remote_side(machine: str, run_id: str, op: str, *args: str, data: bytes | None = None,
                timeout: int = 60) -> subprocess.CompletedProcess:
    """Invoke the destination's installed gate. Keep the transport shell static."""
    return hc_exec(machine, ["sh", "-c", 'exec "$HOME/.local/bin/gate" remote-v2 "$@"',
                             "sh", op, run_id, *args], data, timeout)


def installed_remote_command(op: str, run_id: str, *args: str) -> list[str]:
    return [str(HOME / ".local/bin/gate"), "remote-v2", op, run_id, *args]


def machines() -> list[str] | None:
    try:
        out = subprocess.run([hc_command(), "machine", "ls"], capture_output=True, text=True,
                             timeout=20, check=True).stdout
        listed = json.loads(out)["machines"]
        return [m["name"] for m in listed if m["state"] == "connected" and m["name"] != HOST]
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return None


def probe(machine: str) -> tuple[dict | None, str]:
    """(free heavy slots and CPUs, "") or (None, why the machine cannot take a sandboxed run)."""
    done = remote_side(machine, "-", "probe", timeout=30)
    why = done.stderr.decode(errors="replace").strip().splitlines()
    try:
        found = json.loads(done.stdout.decode().strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None, f"exit {done.returncode}: {why[-1] if why else 'no answer'}"
    if not isinstance(found, dict):
        return None, "invalid runner response"
    if done.returncode != 0 or found.get("protocol") != 2 or found.get("sandbox") is not True:
        return None, found.get("problem") or f"exit {done.returncode}: {why[-1] if why else 'incompatible runner or no sandbox'}"
    if found.get("bounded_writes") is not True:
        return None, "destination runner does not enforce workspace and log limits"
    if any(type(found.get(key)) is not int or found[key] < 0 for key in ("free", "heavy_slots", "cpus")):
        return None, "invalid resource counts from runner"
    return found, ""


def pick_machine(wanted: str) -> tuple[str | None, str, bool, str]:
    """Return the machine, explanation, whether local fallback is allowed, and the metrics log's `pick`:
    first_free (a machine was chosen), or why none was: no_slot, unreachable or no_sandbox.

    With `remote_order` set, `auto` takes the first listed machine that has a free heavy slot; without it, the
    machine with the most free heavy slots."""
    listed = settings()["remote_order"] if wanted == "auto" else []
    order = [m for m in listed if m != HOST]
    if listed and not order:
        return None, f"remote_order lists no machine but {HOST}", True, "no_slot"
    candidates = order or (machines() if wanted == "auto" else [wanted])
    if candidates is None:
        return None, "could not read the connected machine list", False, "unreachable"
    if not candidates:
        return None, "no other machine is connected", True, "unreachable"
    with ThreadPoolExecutor(len(candidates)) as pool:
        found = dict(zip(candidates, pool.map(probe, candidates)))
    usable = {m: info for m, (info, _why) in found.items() if info}
    if not usable:
        answered = any(not why.startswith("exit ") for _info, why in found.values())
        return (None, "; ".join(f"{m}: {why}" for m, (_info, why) in found.items()), False,
                "no_sandbox" if answered else "unreachable")
    if order:
        best = next((m for m in order if m in usable and usable[m]["free"] > 0), None)
        if best is None:
            return (None, f"no free heavy slot on {', '.join(order)} (remote_order), or unreachable",
                    len(usable) == len(candidates), "no_slot")
    else:
        best = max(usable, key=lambda m: (usable[m]["free"], usable[m]["cpus"]))
    selected = usable[best]
    note = f"{best}: {selected['free']} free heavy slot(s) of {selected['heavy_slots']}, {selected['cpus']} CPUs"
    return best, note, False, "first_free"


def tree_files(top: Path, prefix: str = "") -> list[str]:
    """Files git would commit from this tree, submodules' included, that exist now."""
    listed = subprocess.check_output(["git", "-C", str(top), "ls-files", "-z", "--cached", "--others", "--exclude-standard"])
    files = []
    for name in sorted(set(listed.decode().split("\0")) - {""}):
        path = top / name
        if path.is_dir() and not path.is_symlink():
            files += tree_files(path, f"{prefix}{name}/") if (path / ".git").exists() else []
        elif os.path.lexists(path):
            files.append(prefix + name)
    return files


class Unplaceable(Exception):
    """Why a run stays on this host: `code` for the metrics log, the message for the caller."""

    def __init__(self, code: str, why: str):
        super().__init__(why)
        self.code = code


def tooling_worktree() -> tuple[Path, str]:
    """(top, repo) of the git worktree around the current directory, if it is one of the tooling repos."""
    try:
        top = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, stderr=subprocess.DEVNULL).strip())
        urls = subprocess.check_output(["git", "-C", str(top), "remote", "-v"], text=True).split()
    except (OSError, subprocess.CalledProcessError):
        raise Unplaceable("not_a_tooling_repo", "gate run --remote: run it inside a git worktree of a tooling repo")
    allowed = settings().get("remote_repos", REMOTE_REPOS)
    names = {re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]) for url in urls}
    repo = next((name for name in allowed if name in names), None)
    if repo is None:
        raise Unplaceable("not_a_tooling_repo",
                          f"gate run --remote: only for the tooling repos ({', '.join(allowed)}); {top} is none of them")
    return top, repo


def worktree_payload() -> tuple[Path, str, bytes]:
    """(top, repo, tar.gz of the working tree): HEAD plus uncommitted changes and new files, without ignored files.
    Raises Unplaceable when the tree cannot be shipped."""
    top, repo = tooling_worktree()
    try:
        files = tree_files(top)
    except (OSError, subprocess.CalledProcessError):
        raise Unplaceable("not_a_tooling_repo", "gate run --remote: run it inside a git worktree of a tooling repo")
    buffer = io.BytesIO()
    if len(files) > REMOTE_TREE_FILES:
        raise Unplaceable("too_large", "gate run --remote: too many files to ship")
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        expanded = 0
        for name in files:
            member = tar.gettarinfo(str(top / name), arcname=name)
            if member is None or not (member.isfile() or member.issym()):
                raise Unplaceable("too_large", f"gate run --remote: unsupported archive entry {name}")
            expanded += member.size
            if expanded > REMOTE_EXPANDED_BYTES:
                raise Unplaceable("too_large", "gate run --remote: working tree is too large to ship")
            if member.isfile():
                with (top / name).open("rb") as stream:
                    tar.addfile(member, stream)
            else:
                tar.addfile(member)
            if buffer.tell() > REMOTE_TREE_BYTES:
                raise Unplaceable("too_large", "gate run --remote: compressed working tree is too large to ship")
    if buffer.tell() > REMOTE_TREE_BYTES:
        raise Unplaceable("too_large", "gate run --remote: compressed working tree is too large to ship")
    return top, repo, buffer.getvalue()


def run_remote(args: argparse.Namespace, command: list[str], placed: dict | None = None) -> int | None:
    """Run on another machine and return the command's exit code. `placed` is placement's choice
    ({"target", "note", "run_id", "probe_ms"}): its run takes the destination's slot only if one is free at once,
    and None comes back, with nothing printed of the destination's refusal, when it was not."""
    text = command[0] if len(command) == 1 else shlex.join(command)
    if args.net:  # bwrap --share-net would share the host's network, EC2 metadata service and role credentials included
        print("gate: remote runs have no network; run locally if a test needs it.", file=sys.stderr)
        return 1
    try:
        top, repo, payload = worktree_payload()
    except Unplaceable as exc:
        if placed:
            raise
        sys.exit(str(exc))
    if placed:
        run_id, machine, note, local_fallback, pick = placed["run_id"], placed["target"], placed["note"], False, "placed"
        times = {"probe_ms": placed["probe_ms"], "upload_kb": len(payload) // 1024}
    else:
        run_id, asked = new_run_id(), time.monotonic()
        machine, note, local_fallback, pick = pick_machine(args.remote)
        times = {"probe_ms": round(1000 * (time.monotonic() - asked)), "upload_kb": len(payload) // 1024}
    remote_event = lambda target, **fields: log_event("remote", run_id=run_id, target=target, pick=pick, **times,
                                                      **fields)
    if machine is None and (args.remote != "auto" or not local_fallback):
        remote_event(args.remote, exit=1, path_error="start_failed")
        print(f"gate: cannot run remotely: {note}", file=sys.stderr)
        return 1
    if machine is None:
        pick = "local_fallback"
        remote_event("local", path_error="none")
        print(f"gate: no remote run ({note}); running on {HOST}'s gate instead.", file=sys.stderr)
        args.remote, args.local = None, True  # --remote auto already looked elsewhere
        os.environ["GATE_RUN_ID"] = run_id
        return run(args)
    spec = {"repo": repo, "command": text, "cwd": os.path.relpath(os.getcwd(), top), "wait": args.wait and not placed,
            "limit_s": int(args.time_limit * 60), "name": f"{repo}@{HOST}", "source": f"{HOST}:{top}"}
    spec_data = json.dumps(spec).encode()
    if len(spec_data) > REMOTE_SPEC_BYTES:
        sys.exit("gate run --remote: request is too large")
    print(f"gate: running on {note}; shipping {len(payload) // 1024} KB of {top.name}.", file=sys.stderr)
    stop = []
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: stop.append(number))
    mark = time.monotonic()
    upload = remote_side(machine, run_id, "prepare")
    prepared = upload.returncode == 0
    for at in range(0, len(payload), UPLOAD_CHUNK):
        if upload.returncode or stop:
            break
        upload = remote_side(machine, run_id, "upload", str(at), data=payload[at:at + UPLOAD_CHUNK], timeout=300)
    times["upload_s"], mark = round(time.monotonic() - mark, 1), time.monotonic()
    if stop:
        remote_event(machine, exit=128 + stop[0], path_error="stopped")
        if prepared:
            remote_side(machine, run_id, "clean")
        return 128 + stop[0]
    started = upload.returncode == 0 and remote_side(machine, run_id, "start", data=spec_data, timeout=300)
    times["start_s"], mark = round(time.monotonic() - mark, 1), time.monotonic()
    if not started or started.returncode != 0:
        remote_event(machine, exit=1, path_error="start_failed")
        detail = (started or upload).stderr.decode(errors="replace").strip()
        print(f"gate: could not start the run on {machine}: {detail}", file=sys.stderr)
        if prepared:
            remote_side(machine, run_id, "clean")
        return 1
    offset, failures, code, stopped_at, pause, held_at, path_error = 0, 0, None, None, 0.2, None, "none"
    early = b""  # placed: the destination's words before its slot is held, shown only if it does not refuse
    try:
        while code is None:
            if stop and stopped_at is None:
                print(f"gate: stopping the run on {machine}.", file=sys.stderr)
                remote_side(machine, run_id, "stop")
                stopped_at = time.time()
            polled = remote_side(machine, run_id, "poll", str(offset))
            try:
                state = json.loads(polled.stdout.decode().strip().splitlines()[-1])
                failures = 0
            except (ValueError, IndexError):
                failures += 1
                if failures >= 30:
                    print(f"gate: lost contact with {machine}: {polled.stderr.decode(errors='replace').strip()}", file=sys.stderr)
                    remote_side(machine, run_id, "stop")
                    code, path_error = 1, "lost_contact"
                    return 1
                time.sleep(1)
                continue
            if held_at is None and state.get("held"):  # older destinations do not say; then remote_wait_s is null
                held_at = time.monotonic()
            data = base64.b64decode(state["data"])
            offset = state["next"]
            code = state["code"]
            if placed and held_at is None:
                early += data
                if code == REFUSED and not stop:  # its gate refused before the command started
                    path_error = "refused"
                    return None
                if code is None:
                    data = b""
                else:
                    data, early = early, b""
            elif early:
                data, early = early + data, b""
            sys.stdout.buffer.write(data)
            sys.stdout.flush()
            if code is None and stopped_at is not None and time.time() - stopped_at > 30:
                code = 128 + stop[0]
            if code is None and not data:
                time.sleep(pause)
                pause = min(pause * 1.5, 1.0)
            elif data:
                pause = 0.2
        code = 128 + stop[0] if stop else code
        if path_error == "none":
            path_error = ("stopped" if stop else "refused" if code == REFUSED else "time_limit" if code == 124 else
                          "sandbox" if code == REMOTE_OUTPUT_EXCEEDED else "none")
        return code
    finally:
        ended = time.monotonic()
        remote_event(machine, remote_wait_s=round(held_at - mark, 1) if held_at else None,
                     run_s=round(ended - (held_at or mark), 1), exit=code, path_error=path_error)
        if not (placed and path_error == "refused"):  # a refused placement runs, and ends, here instead
            log_event("end", run_id=run_id, placement=f"remote:{machine}", exit=code,
                      run_s=round(ended - (held_at or mark), 1), cpu_s=None, mem_peak_mb=None, oom=None)
        remote_side(machine, run_id, "clean")


# ---------------------------------------------------------------- placement

# `gate run` of a heavy command without --remote places the run: here when this host admits it at once; else on
# the best machine that qualifies, whose gate must grant a slot at once; else here, queued (--wait) or refused.
# The rule and its reasons: docs/IMPLEMENTATION_NOTES.md, "Placement".
PLACE_RECORD_S = 30  # a destination's probe answer is reused for this long, from STATE/place-<machine>.rec
# Programs a placed run may need. A destination's probe lists those its sandbox has, on REMOTE_PATH; "py:pytest"
# means its /usr python3 imports pytest.
# Filters read only their input; a pipe of test output through them is common.
OUTPUT_FILTERS = ("tail", "head", "grep", "wc", "sort", "cut", "tr")
PLACE_TOOLS = ("sh", "bash", "env", "timeout", "nice", "python3", "python", "pytest", "node", "npm", *OUTPUT_FILTERS)
PLACE_PY_MODULES = ("pytest",)
PLACE_PREFIXES = {"env", "timeout", "nice"}
SHELL_BUILTINS = frozenset({"cd", "true", "false", "echo", "printf", "test", "[", "exit", ":", "export", "set", "unset"})
WRITES = {">", ">>", ">|", "&>", "&>>"}
SANDBOX_PATHS = ("/dev/null", "/usr/", "/bin/")  # absolute paths the sandbox shows as they are here


def test_run_needs(argv: list[str]) -> set[str] | None:
    """The tools a test run needs, or None when argv is not a test run: python3 -m unittest|pytest, a python3
    script in a tests/ folder (desk/tests/run.py), pytest, node --test, npm test or npm run test*. Another script
    (python3 x.py, bash x.sh, make) is not one: it may run anything, and need what the sandbox lacks."""
    head, rest = os.path.basename(argv[0]), argv[1:]
    positional = [a for a in rest if not a.startswith("-")]
    if re.fullmatch(r"python3?", head) and rest[:1] == ["-m"] and rest[1:2] in (["unittest"], ["pytest"]):
        return {head, *(["py:pytest"] if rest[1] == "pytest" else [])}
    if re.fullmatch(r"python3?", head) and positional and re.search(r"(^|/)tests?/[^/]+\.py$", positional[0]) \
            and rest.index(positional[0]) == len([a for a in rest[:rest.index(positional[0])] if a.startswith("-")]):
        return {head}
    if head == "pytest":
        return {"pytest"}
    if head == "node" and "--test" in rest:
        return {"node"}
    if head == "npm" and (positional[:1] in (["test"], ["t"]) or
                          positional[:1] == ["run"] and positional[1:2] and positional[1].startswith("test")):
        return {"npm", "node"}
    return None


def argv_needs(argv: list[str], top: Path, cwd: Path) -> tuple[set[str], bool]:
    """(tools, whether it is a test run) of one simple command; raises Unplaceable when it must run here."""
    for at, word in enumerate(argv):
        if word in WRITES and argv[at + 1:at + 2] != ["/dev/null"]:
            raise Unplaceable("writes_file", "it writes a file, which a run elsewhere would not bring back")
        if word.startswith("~") or "$HOME" in word or "${HOME}" in word:
            raise Unplaceable("path_outside", "it names the home directory")
        path = word.split("=", 1)[-1]
        if path.startswith("/") and not path.startswith(SANDBOX_PATHS):
            raise Unplaceable("path_outside", f"it names {path}, outside the worktree that would be shipped")
        if ".." in Path(path).parts and not (cwd / path).resolve().is_relative_to(top):
            raise Unplaceable("path_outside", f"it names {path}, outside the worktree that would be shipped")
    needs: set[str] = set()
    while argv and (re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]) or os.path.basename(argv[0]) in PLACE_PREFIXES):
        head = os.path.basename(argv[0])
        if head in PLACE_PREFIXES:
            needs.add(head)
            argv = skip_flags(argv[1:], PREFIXES[head])
            argv = argv[1:] if head == "timeout" else argv
        else:
            argv = argv[1:]
    if not argv or argv[0] in SHELL_BUILTINS:
        return needs, False
    head, rest = os.path.basename(argv[0]), argv[1:]
    if head in ("sh", "bash"):
        flag = next((i for i, a in enumerate(rest) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)
        script = [a for a in rest[flag + 1:] if a != "--"][:1] if flag is not None else []
        if not script:
            raise Unplaceable("not_a_test_run", f"it runs a {head} script, which may need what the sandbox lacks")
        inner, tests = command_needs(script[0], top, cwd)
        return needs | inner | {head}, tests
    if head in OUTPUT_FILTERS:
        return needs | {head}, False
    tools = test_run_needs(argv)
    if tools is None:
        raise Unplaceable("not_a_test_run", f"{head} is not a test runner that placement ships (python3 -m unittest "
                          "or pytest, pytest, node --test, npm test)")
    return needs | tools, True


def command_needs(command: str, top: Path, cwd: Path) -> tuple[set[str], bool]:
    if SUBSTITUTION.search(command) or "<(" in command:
        raise Unplaceable("shell", "it uses command substitution")
    needs, tests = set(), False
    for argv in segments(command):
        more, test = argv_needs(argv, top, cwd)
        needs, tests = needs | more, tests or test
    return needs, tests


def placement_needs(command: str, top: Path, cwd: Path) -> set[str]:
    """The tools a sandboxed run of `command` from cwd needs on a destination. Raises Unplaceable when it must run
    here: it is not a test run, names a path outside the shipped tree, writes a file, or uses node packages
    (node_modules is not shipped)."""
    needs, tests = command_needs(command, top, cwd)
    if not tests:
        raise Unplaceable("not_a_test_run", "it starts no test run")
    if needs & {"node", "npm"}:
        listed = subprocess.run(["git", "-C", str(top), "ls-files", "-z", "--", "package.json", "*/package.json"],
                                capture_output=True).stdout.decode(errors="replace").split("\0")
        for name in filter(None, listed):
            try:
                found = json.loads((top / name).read_text())
            except (OSError, ValueError):
                continue
            if isinstance(found, dict) and (found.get("dependencies") or found.get("devDependencies")):
                raise Unplaceable("node_modules", f"{name} has dependencies, and node_modules is not shipped")
    return needs


def place_tools() -> list[str]:
    """What a placed run finds in this host's sandbox, for the probe."""
    found = [tool for tool in PLACE_TOOLS if shutil.which(tool, path=REMOTE_PATH)]
    python = shutil.which("python3", path=REMOTE_PATH)
    for module in PLACE_PY_MODULES if python else ():
        check = f"import importlib.util, sys; sys.exit(importlib.util.find_spec({module!r}) is None)"
        try:
            if subprocess.run(["env", "-i", f"PATH={REMOTE_PATH}", python, "-I", "-c", check],
                              capture_output=True, timeout=10).returncode == 0:
                found.append(f"py:{module}")
        except (OSError, subprocess.SubprocessError):
            pass
    return found


def place_record(machine: str) -> tuple[dict | None, str, float | None]:
    """(probe answer, why there is none, its age in seconds when it came from a record under PLACE_RECORD_S old)."""
    path = STATE / f"place-{re.sub(r'[^A-Za-z0-9_.-]', '_', machine)}.rec"  # not *.json: leases() reads those
    try:
        saved = json.loads(path.read_text())
        age = time.time() - saved["ts"]
        if 0 <= age < PLACE_RECORD_S:
            return saved["info"], saved["why"], round(age, 1)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    info, why = probe(machine)
    try:
        write_json(path, {"ts": time.time(), "info": info, "why": why})
    except OSError:
        pass
    return info, why, None


def mark_full(machine: str) -> None:
    """A destination refused: record it full, so callers in the next PLACE_RECORD_S seconds skip it."""
    path = STATE / f"place-{re.sub(r'[^A-Za-z0-9_.-]', '_', machine)}.rec"
    try:
        saved = json.loads(path.read_text())
        write_json(path, {**saved, "ts": time.time(), "info": {**saved["info"], "free": 0}})
    except (OSError, ValueError, KeyError, TypeError):
        pass


def verdict(info: dict | None, why: str, needs: set[str]) -> str:
    if info is None:
        return "unreachable" if why.startswith("exit ") else "no_sandbox"
    if not isinstance(info.get("tools"), list):
        return "old_runner"  # a gate from before placement: `gate run --remote` only
    if needs - set(info["tools"]):
        return "tool"
    return "ok" if info["free"] > 0 else "no_slot"


def placement(text: str, local: list[str]) -> dict:
    """Where `gate run TEXT` goes when this host refused it for `local` reasons ([] when it admits it at once).

    Returns {decision: local|remote, why, target, note, candidates: {machine: ok|no_slot|tool|old_runner|
    no_sandbox|unreachable}, probe_ms, message}. The rule: eligibility (a tooling repo's test run that names no path
    outside the worktree, writes no file and needs no node packages; a destination whose sandbox has the tools),
    then score (remote_order rank, most free slots, lowest CPU pressure avg60, most CPUs), then fallback (here)."""
    if not local:
        return {"decision": "local", "why": "local_free", "message": f"{HOST} has a free slot now"}
    try:
        top, _repo = tooling_worktree()
        needs = placement_needs(text, top, Path.cwd())
    except Unplaceable as exc:
        return {"decision": "local", "why": exc.code, "message": str(exc).removeprefix("gate run --remote: ")}
    asked = time.monotonic()
    order = [m for m in settings()["remote_order"] if m != HOST]
    candidates = order or machines() or []
    with ThreadPoolExecutor(max(1, len(candidates))) as pool:
        found = dict(zip(candidates, pool.map(place_record, candidates)))
    probe_ms = round(1000 * (time.monotonic() - asked))
    verdicts = {m: verdict(info, why, needs) for m, (info, why, _age) in found.items()}
    usable = {m: found[m][0] for m, v in verdicts.items() if v == "ok"}
    if not usable:
        listed = ", ".join(f"{m} {v}" for m, v in verdicts.items()) or "no other machine is connected"
        return {"decision": "local", "why": "no_machine", "candidates": verdicts, "probe_ms": probe_ms,
                "message": f"no other machine qualifies ({listed})"}
    rank = {m: i for i, m in enumerate(order)}
    best = min(usable, key=lambda m: (rank.get(m, 0), -usable[m]["free"], usable[m].get("psi_avg60") or 0,
                                      -usable[m]["cpus"], m))
    info = usable[best]
    note = f"{best}: {info['free']} free heavy slot(s) of {info['heavy_slots']}, {info['cpus']} CPUs"
    return {"decision": "remote", "why": "local_busy", "target": best, "note": note, "candidates": verdicts,
            "probe_ms": probe_ms, "message": f"{HOST} has no room ({'; '.join(local)}); {note}"}


def log_place(run_id: str, choice: dict, local: list[str], fallback: str) -> None:
    quiet(log_event)("place", run_id=run_id, decision=choice["decision"], why=choice["why"],
                     local=reason_codes(local), target=choice.get("target"), candidates=choice.get("candidates"),
                     probe_ms=choice.get("probe_ms"), fallback=fallback)


def place_run(args: argparse.Namespace, command: list[str], text: str, record: dict,
              local: list[str]) -> int | None:
    """Run on another machine when placement picks one and its gate grants a slot at once; None: run here."""
    choice = placement(text, local)
    fallback = "queue" if args.wait else "refuse"
    if choice["decision"] == "local":
        log_place(record["run_id"], choice, local, fallback)
        print(f"gate: stays on {HOST}: {choice['message']}.", file=sys.stderr)
        return None
    log_place(record["run_id"], choice, local, "none")
    print(f"gate: placed on {choice['target']}, because {HOST} has no room ({'; '.join(local)}).", file=sys.stderr)
    handlers = {signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        code = run_remote(args, command, placed={**choice, "run_id": record["run_id"]})
    except Unplaceable as exc:
        code, choice = None, {"decision": "local", "why": exc.code}
    else:
        if code is not None:
            return code
        mark_full(choice["target"])
        choice = {"decision": "local", "why": "remote_refused", "target": choice["target"]}
    finally:
        for signum, handler in handlers.items():  # run_remote's handlers would swallow a stop while queued here
            signal.signal(signum, handler)
    log_place(record["run_id"], choice, local, fallback)
    print(f"gate: {choice.get('target') or 'the other machine'} could not take it after all ({choice['why']}); "
          f"back to {HOST}'s gate.", file=sys.stderr)
    return None


def local_reasons(pool: str, cfg: dict) -> list[str]:
    """Why this host would not admit a run of `pool` now, without taking a slot (as the hook asks)."""
    reasons = overloads(snapshot(), cfg, pool)
    key = POOLS[pool]["slots"]
    if key and not reasons and len(leases_in(pool)) >= int(cfg[key]):
        reasons = [f"all {cfg[key]} {pool} slots are in use"]
    return reasons or (queue_reasons(pool, os.getpid(), cfg) if key else [])


def where(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        sys.exit("gate where: give a command")
    text = command[0] if len(command) == 1 else shlex.join(command)
    cfg = settings()
    pool = "narrow" if classify(text) == "narrow" else "heavy"
    local = local_reasons(pool, cfg)
    if OFF.exists():
        choice = {"decision": "local", "why": "off", "message": f"the gate is off on {HOST}"}
    elif cfg["placement"] == "off":
        choice = {"decision": "local", "why": "placement_off", "message": f"placement is off in {CONFIG / 'config.json'}"}
    elif pool != "heavy":
        choice = {"decision": "local", "why": "narrow", "message": "a narrow run (one test file) stays here"}
    else:
        choice = placement(text, local)
    if choice["decision"] == "local" and local:
        choice["fallback"] = "queue with --wait, else refuse"
    if args.json:
        print(json.dumps({"host": HOST, "pool": pool, "local": local, **choice}, indent=2))
        return 0
    lines = [f"{'Runs on ' + choice['target'] if choice['decision'] == 'remote' else 'Runs here, on ' + HOST}: "
             f"{choice['message']}."]
    if local:
        lines.append(f"{HOST} now: {'; '.join(local)}.")
    for machine, said in (choice.get("candidates") or {}).items():
        lines.append(f"  {machine}: {said}")
    if choice.get("fallback"):
        lines.append(f"Here: {choice['fallback']}.")
    print("\n".join(lines))
    return 0


# The destination runs `remote-v2 OP RUN_ID ...` using its own installation.

def sandbox_argv(work: Path, limits: tuple[int, int] | None = None) -> list[str] | None:
    """bwrap, started with an empty environment, with only /usr, a few /etc files and the scratch dir, and no
    network; None when bwrap cannot run here. bwrap is the sandbox's PID 1, so its /proc/1/environ is visible.
    limits (address-space bytes, processes) become the command's RLIMIT_AS and RLIMIT_NPROC: RLIMIT_NPROC counts
    the sandbox's own user namespace, so it is per run."""
    env = {"PATH": REMOTE_PATH, "HOME": str(REMOTE_JOB_ROOT / "home"), "TMPDIR": str(REMOTE_TMP), "LANG": "C.UTF-8"}
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None
    argv = ["env", "-i", bwrap, "--ro-bind", "/usr", "/usr", "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
            "--dir", "/etc"]
    for name in SANDBOX_ETC:
        argv += ["--ro-bind-try", f"/etc/{name}", f"/etc/{name}"]
    node = shutil.which("node", path=REMOTE_PATH)
    if node:  # /usr/local/bin/node may link to a tarball install such as /opt/node-vX/bin/node: show that install only
        real = Path(node).resolve()
        root = real.parent.parent if real.parent.name == "bin" else real.parent
        if not real.is_relative_to("/usr"):
            argv += ["--ro-bind", str(root), str(root)]
    # --unshare-all less the cgroup namespace, so the command can see which unit holds it; the user namespace is
    # required (not -try), since RLIMIT_NPROC would otherwise count every process of the user on the host.
    root = REMOTE_JOB_ROOT
    argv += ["--size", str(REMOTE_WORKSPACE_BYTES), "--tmpfs", str(REMOTE_TMP),
             "--dir", str(root), "--ro-bind", str(work / "tree"), str(root / "input"),
             "--remount-ro", "/", "--remount-ro", "/dev", "--remount-ro", "/proc", "--chdir", str(root),
             "--unshare-user", "--disable-userns", "--unshare-ipc", "--unshare-pid",
             "--unshare-net", "--unshare-uts", "--die-with-parent", "--new-session", "--clearenv"]
    for key, value in env.items():
        argv += ["--setenv", key, value]
    if limits:
        argv += ["--", "prlimit", f"--as={limits[0]}", f"--nproc={limits[1]}", "--"]
    return argv


def sandbox_problem() -> str:
    """Why the sandbox cannot run a command here; "" when it can."""
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        (work / "tree").mkdir()
        argv = sandbox_argv(work, (1 << 30, 64))  # prlimit included
        if argv is None:
            return "no bwrap"
        try:
            done = subprocess.run([*argv, "/bin/sh", "-c", SNAPSHOT, "sh", str(REMOTE_JOB_ROOT), ".", "true"],
                                  capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"sandbox: {exc}"
        why = done.stderr.decode(errors="replace").strip().splitlines()
        return f"sandbox exit {done.returncode}: {why[-1] if why else ''}" if done.returncode else ""


def sweep_remote() -> None:
    """Remove scratch dirs left by runs that ended without cleaning up (killed hosts, lost callers)."""
    for base in REMOTE_DIR.glob("*"):
        if not RUN_ID.fullmatch(base.name):
            continue
        try:
            pid = int((base / "pid").read_text())
        except (OSError, ValueError):
            pid = 0
        try:
            old = time.time() - base.stat().st_mtime > REMOTE_SWEEP_S
        except OSError:
            continue
        if old and not (pid and alive(pid)):
            shutil.rmtree(base, ignore_errors=True)


def caller_gone(base: Path) -> bool:
    try:
        return time.time() - (base / "heartbeat").stat().st_mtime > HEARTBEAT_S
    except OSError:
        return True  # the caller has cleaned the run dir


class RemoteLog:
    """Drain job output through the supervisor, with one byte budget for both pipes and diagnostics."""

    def __init__(self, stream):
        self.stream = stream
        self.pipes = selectors.DefaultSelector()
        self.notice = f"\ngate: remote output exceeded the {REMOTE_LOG_BYTES}-byte log limit.\n".encode()
        self.remaining = REMOTE_LOG_BYTES - len(self.notice)
        self.exceeded = False

    def start(self, argv, **kwargs):
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, **kwargs)
        self.pipes.register(proc.stdout, selectors.EVENT_READ)
        return proc

    def pump(self, timeout=0):
        events = self.pipes.select(timeout)
        for key, _ in events:
            chunk = os.read(key.fd, 64 << 10)
            if chunk:
                self.write(chunk)
            else:
                self.pipes.unregister(key.fileobj)
                key.fileobj.close()
        return bool(events)

    def write(self, data):
        if self.exceeded:
            return
        accepted = data[:self.remaining]
        self.stream.write(accepted)
        self.remaining -= len(accepted)
        if len(accepted) < len(data):
            self.stream.write(self.notice)
            self.exceeded = True
        self.stream.flush()

    def close(self):
        for key in self.pipes.get_map().values():
            key.fileobj.close()
        self.pipes.close()


def supervise(proc: subprocess.Popen, base: Path, log: RemoteLog, stopped: list[int], done=lambda: False,
              lost=lambda: "") -> int | None:
    """Report and end only the run if its caller, admission or output budget is lost."""
    stopped_at = None
    while True:
        log.pump(0.2)
        code = proc.poll()
        if code is not None:
            while not log.exceeded and log.pump():
                pass  # deliver any output queued before the command exited
            if log.exceeded:
                return REMOTE_OUTPUT_EXCEEDED
            return 128 - code if code < 0 else code
        why = "" if stopped_at is not None else (
            "the remote output budget was exhausted" if log.exceeded else
            "the runner was signalled" if stopped else
            f"the caller stopped polling for {HEARTBEAT_S:.0f}s" if caller_gone(base) else lost())
        if why:
            log.write(f"\ngate: {why}; ending the run.\n".encode())
            proc.terminate()
            stopped_at = time.monotonic()
        elif stopped_at is not None and time.monotonic() - stopped_at > 20:
            proc.kill()
        elif stopped_at is None and done():
            return None


def remote_exec(base: Path) -> int:
    """The runner, in its own unit. It takes a heavy slot from the host's installed gate by running `remote-v2 hold`
    through it, and runs the sandboxed command itself, so the unit's MemoryMax and TasksMax cover the command (an
    installed gate starts what it runs in a scope of gate.slice, outside this unit). Writes the exit code, stays
    until the caller has read it, then removes the run dir. A caller that stops polling ends the run."""
    try:
        require_remote_unit(base.name)
    except (OSError, ValueError) as exc:
        (base / "log").write_text(f"gate: destination unit refused the remote run: {exc}\n")
        publish_remote_exit(base, 1)
        return 1
    (base / "pid").write_text(str(os.getpid()))
    spec = json.loads((base / "spec.json").read_text())
    work = base / "work"
    code, holder, log = 1, None, None
    stopped: list[int] = []
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: stopped.append(number))
    cfg = settings()
    try:
        with (base / "log").open("ab") as stream:
            log = RemoteLog(stream)
            gate = HOME / ".local/bin/gate"
            argv = [str(gate), "run", "--pool", "heavy", "--name", spec["name"],
                    *(["--wait", "--max-wait", str(REMOTE_MAX_WAIT_S)] if spec["wait"] else []), "--",
                    *installed_remote_command("hold", base.name)]
            env = {**os.environ, "GATE_SOURCE": spec["source"], "GATE_REMOTE_COMMAND": spec["command"],
                   "GATE_RUN_ID": base.name}
            env.pop(NESTED, None)
            holder = log.start(argv, env=env)
            code = supervise(holder, base, log, stopped, done=(base / "held").exists)
            if code is not None:  # refused (75, relayed), or ended before the slot was taken
                return code
            try:
                unpack_remote_tree(base)
            except (OSError, ValueError, tarfile.TarError) as exc:
                log.write(f"gate: could not prepare the worktree: {exc}\n".encode())
                code = 1
                return code
            if stopped or caller_gone(base):
                log.write(b"gate: stopped before starting the remote command.\n")
                code = 1
                return code
            child = log.start(installed_remote_command("job", base.name))
            job_started = time.time()
            code = supervise(child, base, log, stopped,
                             lost=lambda: f"{HOST}'s gate let go of the slot" if holder.poll() is not None else "")
            if code == 124:
                log.write(f"\ngate: the time limit of {spec['limit_s']}s on {HOST} ended the run.\n".encode())
            if unit_oom_kills(base.name):
                cap = memory_bytes(cfg["remote_memory_max"]) / (1 << 30)
                log.write(f"\ngate: note: the command hit the {cap:g} GB memory cap on {HOST}.\n".encode())
            try:
                usage = cgroup_usage(remote_cgroup(base.name))
            except (OSError, ValueError):
                usage = {}
            log_event("end", run_id=base.name, placement="local", source=spec["source"].split(":", 1)[0][:64],
                      exit=code, run_s=round(time.time() - job_started, 1), cpu_s=usage.get("cpu_s"),
                      mem_peak_mb=usage.get("mem_peak_mb"), oom=usage.get("oom"))
        return code
    finally:
        if log is not None:
            log.close()
        try:
            (base / "release").touch()
        except OSError:
            pass
        if holder is not None:
            try:
                holder.wait(timeout=15)
            except subprocess.TimeoutExpired:
                holder.terminate()
        shutil.rmtree(work, ignore_errors=True)
        publish_remote_exit(base, code)


def publish_remote_exit(base: Path, code: int) -> None:
    staged = base / "code.tmp"
    try:
        staged.write_text(str(code))
        staged.replace(base / "code")
    except OSError:
        pass  # the caller gave up and cleaned the run dir
    while not caller_gone(base):
        time.sleep(1)
    shutil.rmtree(base, ignore_errors=True)


def remote_job(base: Path) -> int:
    """Run the data-only remote request inside the installed sandbox."""
    require_remote_unit(base.name)
    spec = json.loads((base / "spec.json").read_text())
    work = base / "work"
    cfg = settings()
    holder = int((base / "held").read_text())
    if OFF.exists() or not alive(holder) or (base / "release").exists():
        raise ValueError("remote job has no active resource admission")
    sandbox = sandbox_argv(work, (memory_bytes(cfg["remote_memory_max"]), int(cfg["remote_tasks_max"])))
    if sandbox is None:
        raise ValueError("no bwrap on this host")
    argv = [*sandbox, "/bin/sh", "-c", SNAPSHOT, "sh", str(REMOTE_JOB_ROOT), spec["cwd"], spec["command"]]
    return remote_limit(spec["limit_s"], argv)


def remote_cgroup(run_id: str) -> Path:
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    group = next((line[3:] for line in groups if line.startswith("0::")), "")
    if Path(group).name != f"gate-remote-{run_id}.service":
        raise ValueError("remote job requires its destination systemd unit")
    return Path("/sys/fs/cgroup") / group.lstrip("/")


def require_remote_unit(run_id: str) -> None:
    group = remote_cgroup(run_id)
    cfg = settings()
    if (int((group / "memory.max").read_text()) > memory_bytes(cfg["remote_memory_max"]) or
            int((group / "pids.max").read_text()) > int(cfg["remote_tasks_max"]) or
            int((group / "memory.swap.max").read_text()) != 0):
        raise ValueError("destination systemd unit lacks the configured job limits")


def unit_oom_kills(run_id: str) -> int:
    """OOM kills in the remote run's own cgroup."""
    try:
        events = (remote_cgroup(run_id) / "memory.events").read_text()
    except (OSError, ValueError):
        return 0
    return next((int(line.split()[1]) for line in events.splitlines() if line.startswith("oom_kill ")), 0)


def remote_hold(base: Path) -> int:
    """Run through the host's gate: hold its heavy slot until the runner releases it, ends, or the run dir goes."""
    if OFF.exists() or not held_by_ancestor():
        raise ValueError("remote job has no active resource admission")
    (base / "held").write_text(str(os.getpid()))
    try:
        runner = int((base / "pid").read_text())
    except (OSError, ValueError):
        return 1
    while alive(runner) and (base / "spec.json").exists() and not (base / "release").exists():
        time.sleep(0.5)
    return 0


def memory_bytes(size: str | int) -> int:
    """systemd's MemoryMax syntax (2G, 512M, bytes) in bytes."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)B?\s*", str(size), re.IGNORECASE)
    if not match:
        raise ValueError(f"remote_memory_max: not a size: {size!r}")
    return int(float(match.group(1)) * 1024 ** " KMGT".index(match.group(2).upper() or " "))


def remote_limit(seconds: float, argv: list[str]) -> int:
    """`timeout -k 10 SECONDS ARGV`, which macOS lacks: exit 124 when the time limit ends the command."""
    child = subprocess.Popen(argv)
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: child.send_signal(number))
    try:
        code = child.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        child.terminate()
        try:
            child.wait(timeout=10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        return 124
    return 128 - code if code < 0 else code


def remote_start(base: Path, spec: dict) -> int:
    problem = remote_support_problem()
    if problem:
        raise ValueError(problem)
    with (base / "upload.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (base / "spec.json").exists() or not (base / "tree.tgz").is_file():
            raise ValueError("run already started or missing worktree")
        (base / "spec.json").write_text(json.dumps(spec))
        (base / "heartbeat").touch()
    cfg = settings()
    runner = installed_remote_command("exec", base.name)
    unit = ["systemd-run", "--user", "--quiet", "--collect", f"--unit=gate-remote-{base.name}",
            "--slice=gate-background.slice", "-p", "Nice=10",
            "-p", f"RuntimeMaxSec={spec['limit_s'] + REMOTE_MAX_WAIT_S + 120}",
            "-p", f"MemoryMax={cfg['remote_memory_max']}", "-p", "MemorySwapMax=0",  # swap would page a hog, not end it
            "-p", "OOMPolicy=continue",  # the OOM killer ends the hog; the run goes on to report it
            "-p", f"TasksMax={int(cfg['remote_tasks_max'])}",
            "-p", f"ExecStopPost=/bin/rm -rf {base}", f"--setenv=HOME={HOME}", "--", *runner]
    return launch_remote_unit(unit, runner)


def launch_remote_unit(unit: list[str], runner: list[str]) -> int:
    if LINUX:
        try:
            done = subprocess.run(unit, stdin=subprocess.DEVNULL, capture_output=True)
            why = done.stderr.decode(errors="replace").strip().splitlines()[-1:] if done.returncode else []
        except OSError as exc:
            done, why = None, [str(exc)]
        if done is None or done.returncode:
            print(f"systemd-run failed on {HOST} ({why[0] if why else 'no reason given'}); refusing to run without "
                  f"the unit's MemoryMax and TasksMax", file=sys.stderr)
            return 1
        print(json.dumps({"launch": "systemd"}))
        return 0
    raise ValueError("remote runs require Linux systemd resource controls")


def remote_poll(base: Path, offset: int) -> int:
    if not (base / "spec.json").exists():
        print(json.dumps({"data": "", "next": offset, "code": 137}))
        return 0
    try:
        (base / "heartbeat").touch()
    except OSError:
        pass
    try:
        pid = int((base / "pid").read_text())
    except (OSError, ValueError):
        pid = 0
    running = alive(pid) if pid else time.time() - (base / "spec.json").stat().st_mtime < 60
    try:
        code = int((base / "code").read_text())
    except (OSError, ValueError):
        code = None if running else 137
    with (base / "log").open("rb") if (base / "log").exists() else open(os.devnull, "rb") as log:
        log.seek(offset)
        data = log.read(1 << 20)
    if data and code is not None and len(data) == 1 << 20:
        code = None  # more output to fetch first
    print(json.dumps({"data": base64.b64encode(data).decode(), "next": offset + len(data), "code": code,
                      "held": (base / "held").exists()}))
    return 0


def remote_stop(base: Path) -> int:
    try:
        os.kill(int((base / "pid").read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    return 0


def remote_support_problem() -> str:
    if OFF.exists():
        return "destination resource gate is off"
    if not LINUX or not shutil.which("systemd-run"):
        return "remote runs require Linux systemd resource controls"
    return sandbox_problem()


def remote_probe() -> int:
    cfg = settings()
    held = leases()
    busy = len([l for l in held if l["pool"] in ("heavy", "wait:heavy")])
    free = 0 if overloads(snapshot(), cfg, "heavy") else max(0, int(cfg["heavy_slots"]) - busy)
    problem = remote_support_problem()
    snap = snapshot()
    print(json.dumps({"protocol": 2, "host": HOST, "cpus": CPUS, "heavy_slots": int(cfg["heavy_slots"]),
                      "free": free, "sandbox": not problem, "problem": problem, "bounded_writes": True,
                      "tools": place_tools() if not problem else [], "psi_avg60": snap["cpu_pressure_avg60_pct"]}))
    return 0


def check_remote_disk(path: Path, reserve: int) -> None:
    usage = shutil.disk_usage(path)
    threshold = settings()["max_disk_used_pct"]
    if usage.free < reserve or 100 * (usage.used + reserve) / usage.total >= threshold:
        raise ValueError("insufficient destination disk headroom")


def unpack_remote_tree(base: Path) -> None:
    check_remote_disk(base, REMOTE_EXPANDED_BYTES)
    work = base / "work"
    expanded = 0
    (work / "tree").mkdir(parents=True)
    with tarfile.open(base / "tree.tgz", mode="r|gz") as tar:
        seen = set()
        for member in tar:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or ".git" in path.parts or not path.parts:
                raise ValueError("invalid worktree archive path")
            if len(seen) >= REMOTE_TREE_FILES or member.name in seen:
                raise ValueError("too many or duplicate archive entries")
            seen.add(member.name)
            expanded += member.size
            if member.size < 0 or expanded > REMOTE_EXPANDED_BYTES:
                raise ValueError("expanded worktree is too large")
            if not (member.isfile() or member.issym()):
                raise ValueError(f"unsupported archive entry {member.name}")
            tar.extract(member, work / "tree", filter="data")
    (base / "tree.tgz").unlink()


def read_remote_spec() -> dict:
    raw = sys.stdin.buffer.read(REMOTE_SPEC_BYTES + 1)
    if len(raw) > REMOTE_SPEC_BYTES:
        raise ValueError("request is too large")
    spec = json.loads(raw)
    if not isinstance(spec, dict) or set(spec) != {"repo", "command", "cwd", "wait", "limit_s", "name", "source"}:
        raise ValueError("invalid request fields")
    for key in ("repo", "command", "cwd", "name", "source"):
        if not isinstance(spec[key], str) or not spec[key] or "\0" in spec[key]:
            raise ValueError(f"invalid request field {key}")
    if spec["repo"] not in settings().get("remote_repos", REMOTE_REPOS):
        raise ValueError("repository is not allowed on this host")
    cwd = Path(spec["cwd"])
    if cwd.is_absolute() or ".." in cwd.parts:
        raise ValueError("working directory must be inside the worktree")
    if type(spec["wait"]) is not bool or type(spec["limit_s"]) is not int or not 1 <= spec["limit_s"] <= REMOTE_MAX_RUN_S:
        raise ValueError("invalid wait flag or run time limit")
    return spec


def stage_remote_tree(base: Path, offset: int) -> int:
    chunk = sys.stdin.buffer.read(UPLOAD_CHUNK + 1)
    if not chunk or len(chunk) > UPLOAD_CHUNK or offset < 0 or offset + len(chunk) > REMOTE_TREE_BYTES:
        raise ValueError("invalid worktree chunk size")
    if OFF.exists():
        raise ValueError("destination resource gate is off")
    check_remote_disk(base, len(chunk))
    with (base / "upload.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (base / "spec.json").exists():
            raise ValueError("run already started")
        with (base / "tree.tgz").open("ab") as out:
            if out.tell() != offset:
                raise ValueError("unexpected worktree offset")
            out.write(chunk)
    return 0


def remote_side_main(args: argparse.Namespace) -> int:
    try:
        if args.op == "probe":
            return remote_probe()
        if not RUN_ID.fullmatch(args.run_id):
            raise ValueError("bad run id")
        base = REMOTE_DIR / args.run_id
        os.umask(0o077)
        if args.op == "prepare":
            if OFF.exists():
                raise ValueError("destination resource gate is off")
            REMOTE_DIR.mkdir(parents=True, exist_ok=True)
            check_remote_disk(REMOTE_DIR, 0)
            with (REMOTE_DIR / ".stage.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                sweep_remote()
                if sum(RUN_ID.fullmatch(p.name) is not None for p in REMOTE_DIR.iterdir()) >= REMOTE_MAX_STAGED:
                    raise ValueError("too many staged or running jobs")
                base.mkdir()
            return 0
        if args.op == "clean":
            shutil.rmtree(base, ignore_errors=True)
            return 0
        return {"upload": lambda: stage_remote_tree(base, int(args.extra[0])),
                "start": lambda: remote_start(base, read_remote_spec()),
                "exec": lambda: remote_exec(base),
                "hold": lambda: remote_hold(base),
                "job": lambda: remote_job(base),
                "poll": lambda: remote_poll(base, int(args.extra[0])),
                "stop": lambda: remote_stop(base)}[args.op]()
    except (OSError, ValueError, IndexError) as exc:
        print(f"remote-v2: {exc}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- metrics log

# One JSON line per event in STATE/metrics-YYYY-MM.jsonl (UTC month), mode 0600, the newest METRICS_MONTHS kept.
# Each line is one O_APPEND write under METRICS_LINE_MAX bytes, so concurrent writers leave whole lines. A line
# holds no command, summary or environment: only `fp`, the summary's keyed fingerprint, to group repeats.
METRICS_VERSION = 1
METRICS_MONTHS = 3
METRICS_LINE_MAX = 4096
METRIC_ROLES = ("lead", "worker", "verifier")
PROC_STAT = Path("/proc/stat")
SAMPLE_CPU = STATE / "sample-cpu.last"  # not *.json: leases() reads every STATE/*.json as a lease, older gates too
# Refusal text (overloads, queue_reasons, admit) to its code. Matched on the text's start.
REASON_CODES = (("CPU pressure", "cpu_pressure"), ("load ", "cpu_pressure"), ("memory ", "memory"),
                ("disk ", "disk"), ("all ", "slots_full"))


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{os.urandom(4).hex()}"


def reason_codes(reasons: list[str]) -> list[str]:
    codes = [next((code for start, code in REASON_CODES if reason.startswith(start)), "queue_ahead"
                  if "earlier request" in reason else "other") for reason in reasons]
    return sorted(set(codes))


def hc_json(*args: str) -> dict | None:
    try:
        done = subprocess.run([hc_command(), *args, "--json"], capture_output=True, text=True, timeout=2,
                              stdin=subprocess.DEVNULL)
        found = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return found if isinstance(found, dict) else None


_CONTEXT: dict = {}


def terminal_context() -> dict:
    """term, desk, role and item of the calling Herdr terminal, from its labels; empty outside one."""
    if not _CONTEXT:
        term = os.environ.get("HC_TERMINAL_ID", "")
        term = term if re.fullmatch(r"t[0-9a-z]{1,8}", term) else None
        labels = (hc_json("get", term) or {}).get("labels") if term else None
        labels = labels if isinstance(labels, dict) else {}
        text = lambda key: str(labels.get(key) or "")
        shaped = lambda value, pattern: value if re.fullmatch(pattern, value) else None
        _CONTEXT.update(term=term, desk=shaped(os.path.basename(text("desk").rstrip("/")), r"[a-z0-9_-]{1,32}"),
                        role=text("role") if text("role") in METRIC_ROLES else "other",
                        item=shaped(text("item").removeprefix("^"), r"[a-z0-9]{1,64}"))
    return _CONTEXT


def agent_sessions() -> list[dict] | None:
    """This host's live agent terminals, from one `hc ls`; None when hc cannot say within 2 s."""
    found = hc_json("ls")
    terminals = found.get("terminals") if found else None
    if not isinstance(terminals, list):
        return None
    return [t for t in terminals if isinstance(t, dict) and t.get("agent") and t.get("machine") in (None, HOST)]


def metrics_files() -> list[Path]:
    return sorted(STATE.glob("metrics-[0-9][0-9][0-9][0-9]-[0-9][0-9].jsonl"))


def quiet(log):
    """A metrics writer that never raises: the metrics log must not change what the gate does or returns."""
    @functools.wraps(log)
    def logged(*args, **kwargs) -> None:
        try:
            log(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            print(f"gate: could not write the metrics log: {exc}", file=sys.stderr)
    return logged


def log_event(ev: str, **fields) -> None:
    """Append one event. Never raises: the metrics log must not stop the work it measures."""
    try:
        now = time.time()
        line = {"v": METRICS_VERSION, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "host": HOST,
                "ev": ev, **terminal_context(), **fields}
        data = (json.dumps(line, separators=(",", ":")) + "\n").encode()
        if len(data) >= METRICS_LINE_MAX:  # keep the numbers; drop lists and long strings
            line = {k: v for k, v in line.items() if not isinstance(v, (list, dict)) and len(str(v)) <= 64}
            data = (json.dumps({**line, "truncated": 1}, separators=(",", ":")) + "\n").encode()[:METRICS_LINE_MAX]
        path = STATE / f"metrics-{time.strftime('%Y-%m', time.gmtime(now))}.jsonl"
        STATE.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, data) < len(data):  # a short write: end the broken line so the next one starts whole
                os.write(fd, b"\n")
        finally:
            os.close(fd)
        if new:
            for old in metrics_files()[:-METRICS_MONTHS]:
                old.unlink(missing_ok=True)
    except Exception as exc:  # noqa: BLE001
        print(f"gate: could not write the metrics log: {exc}", file=sys.stderr)


def host_fields(snap: dict | None = None) -> dict:
    snap = snap or snapshot()
    return {"psi_some_avg10": snap["cpu_pressure_pct"], "psi_some_avg60": snap["cpu_pressure_avg60_pct"],
            "load1": snap["load1"], "mem_avail_pct": snap["mem_available_pct"]}


@quiet
def log_admit_off(pool: str, run_id: str, fp: str | None) -> None:
    log_event("admit", pool=pool, outcome="admitted", wait_s=0, reasons=["off"], **host_fields(), run_id=run_id, fp=fp)


@quiet
def log_admit(pool: str, outcome: str, record: dict, reasons: list[str], cfg: dict, fp: str | None) -> None:
    held = leases()
    key = POOLS[pool]["slots"]
    log_event("admit", pool=pool, outcome=outcome, wait_s=round(time.time() - record["started"], 1),
              reasons=reason_codes(reasons), **host_fields(),
              slots_used=len([l for l in held if l["pool"] == pool]), slots_total=int(cfg[key]) if key else None,
              waiters=len([l for l in held if l["pool"] == f"wait:{pool}"]), run_id=record["run_id"], fp=fp)


def cgroup_usage(group: Path) -> dict:
    """cpu_s, mem_peak_mb and oom of a cgroup v2 directory; {} when unreadable."""
    try:
        stat = dict(line.split() for line in (group / "cpu.stat").read_text().splitlines())
        events = dict(line.split() for line in (group / "memory.events").read_text().splitlines())
        return {"cpu_s": round(int(stat["usage_usec"]) / 1e6, 1),
                "mem_peak_mb": round(int((group / "memory.peak").read_text()) / 2**20),
                "oom": int(int(events.get("oom_kill", 0)) > 0)}
    except (OSError, ValueError, KeyError):
        return {}


class ScopeWatch:
    """Reads, every second, the cgroup of a command `gate run` started in its own scope under gate.slice. The
    scope is gone once the command ends, so the last reading stands for the whole run."""

    def __init__(self, pid: int):
        self.pid, self.usage, self.stopped = pid, {}, threading.Event()
        self.thread = threading.Thread(target=self.poll, daemon=True)
        self.thread.start()

    def poll(self) -> None:
        while True:
            try:
                group = next(line[3:] for line in Path(f"/proc/{self.pid}/cgroup").read_text().splitlines()
                             if line.startswith("0::"))
            except (OSError, StopIteration):
                group = ""
            if "/gate.slice/" in group and group.endswith(".scope"):
                self.usage = cgroup_usage(Path("/sys/fs/cgroup") / group.lstrip("/")) or self.usage
            if self.stopped.wait(1):
                return

    def result(self, rusage) -> dict:
        """The scope's numbers, or the child's own rusage where they are missing or lower."""
        self.stopped.set()
        cpu = round(rusage.ru_utime + rusage.ru_stime, 1)
        rss = round(rusage.ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10))
        return {"cpu_s": max(cpu, self.usage.get("cpu_s", 0)), "mem_peak_mb": max(rss, self.usage.get("mem_peak_mb", 0)),
                "oom": self.usage.get("oom", 0)}


ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")


def spawn_attempt(attempt_of: str | None) -> tuple[int | None, float | None]:
    """(attempt number, seconds since the first attempt) of a spawn retried under the same --attempt-of ID;
    (None, None) while another gate holds the counter's lock, which a spawn never waits for."""
    if not attempt_of:
        return 1, 0.0
    folder = STATE / "spawn-attempts"
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in folder.glob("*.json"):
        try:
            if now - old.stat().st_mtime > 7 * 86400:
                old.unlink()
        except OSError:
            pass
    path = folder / f"{hashlib.sha256(attempt_of.encode()).hexdigest()[:16]}.json"
    with (folder / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("gate: the spawn attempt counter is busy; logging this attempt without its number.",
                  file=sys.stderr)
            return None, None
        try:
            seen = json.loads(path.read_text())
            first, attempt = float(seen["first"]), int(seen["attempts"]) + 1
        except (OSError, ValueError, KeyError, TypeError):
            first, attempt = now, 1
        write_json(path, {"first": first, "attempts": attempt})
    return attempt, round(now - first, 1)


@quiet
def log_spawn(outcome: str, attempt_of: str | None, snap: dict | None = None) -> None:
    """One spawn event. Called with no gate lock held; its hc calls (`hc get` and `hc ls`, 4 s at most) never
    delay another start."""
    attempt, since = spawn_attempt(attempt_of)
    live = agent_sessions()
    snap = snap or snapshot()
    log_event("spawn", outcome=outcome, attempt=attempt, since_first_s=since,
              psi_some_avg10=snap["cpu_pressure_pct"], psi_some_avg60=snap["cpu_pressure_avg60_pct"],
              live_sessions=len(live) if live is not None else None)


def spawn_refusal_outcome(reasons: list[str]) -> str:
    codes = reason_codes(reasons)
    return "refused_cpu" if "cpu_pressure" in codes else f"refused_{codes[0]}"


def cpu_times() -> list[int] | None:
    try:
        return [int(x) for x in PROC_STAT.read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None


def sample(args: argparse.Namespace) -> int:
    """One `sample` event: run every 60 s by gate-sample.timer. CPU busy and steal are since the previous sample
    (kept in SAMPLE_CPU); the first sample after a gap of over 5 minutes has them null."""
    now, times = time.time(), cpu_times()
    busy = steal = None
    try:
        last = json.loads((SAMPLE_CPU).read_text())
        if times and now - last["at"] < 300 and len(last["times"]) == len(times):
            delta = [a - b for a, b in zip(times, last["times"])]
            total = sum(delta[:8])  # user nice system idle iowait irq softirq steal; guest is inside user
            if total > 0:
                busy = round(100 * (total - delta[3] - delta[4]) / total, 1)
                steal = round(100 * delta[7] / total, 1) if len(delta) > 7 else None
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if times:
        write_json(SAMPLE_CPU, {"at": now, "times": times})
    psi = {scope: read_psi(path) for scope, path in PSI_FILES.items()}
    avg60 = lambda scope, kind="some": (psi[scope] or {}).get(kind, {}).get("avg60")
    held, snap, live = leases(), snapshot(), agent_sessions()
    log_event("sample", cpu_busy_pct=busy, steal_pct=steal, psi_some_avg60_app=avg60("agents"),
              psi_some_avg60_gate=avg60("gate"), psi_some_avg60_host=avg60("host"),
              psi_full_avg60=avg60("host", "full"), load1=snap["load1"], mem_avail_pct=snap["mem_available_pct"],
              heavy_used=len([l for l in held if l["pool"] == "heavy"]), heavy_total=int(settings()["heavy_slots"]),
              bg_used=len([l for l in held if l["pool"] == "job"]),
              waiters=len([l for l in held if l["pool"].startswith("wait:")]),
              sessions_working=len([t for t in live if t.get("status") == "working"]) if live is not None else None,
              sessions_live=len(live) if live is not None else None)
    return 0


def since_seconds(text: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([mhd])", text.strip())
    if not match:
        raise argparse.ArgumentTypeError("give a span such as 90m, 24h or 7d")
    return float(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2)]


def percentile(values: list[float], share: float) -> float | None:
    values = sorted(v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool))
    if not values:
        return None
    return values[min(len(values) - 1, int(share * len(values)))]


def spread(values: list) -> dict:
    found = [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return {"n": len(found), "p50": percentile(found, 0.5), "p90": percentile(found, 0.9),
            "max": max(found) if found else None}


def tally(values) -> dict:
    counts: dict = {}
    for value in values:
        counts[str(value)] = counts.get(str(value), 0) + 1
    return dict(sorted(counts.items(), key=lambda item: -item[1]))


def heavy_busy_by_hour(samples: list[dict]) -> dict:
    """Mean heavy-slot use per UTC hour, in percent, from samples that carry heavy_total."""
    hours: dict = {}
    for e in samples:
        used, total = e.get("heavy_used"), e.get("heavy_total")
        if isinstance(used, int) and isinstance(total, int) and total > 0:
            hours.setdefault(str(e.get("ts", ""))[:13], []).append(100 * min(used, total) / total)
    return {hour: round(sum(v) / len(v), 1) for hour, v in sorted(hours.items())}


def number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def run_times(events: list[dict]) -> dict:
    """Heavy runs submitted on this host, by run_id, grouped by how they were placed: placed_local and
    placed_remote (placement decided), explicit_remote (--remote), unplaced (no place event: before placement, or
    with it off). start_s is submit to the command starting, finish_s submit to its end."""
    runs: dict = {}
    theirs = {e.get("run_id") for e in events if e.get("source")}  # runs this host took for another one
    for e in events:
        if e.get("run_id") and e["run_id"] not in theirs:
            runs.setdefault(e["run_id"], {}).setdefault(e.get("ev"), []).append(e)
    groups: dict = {}
    for evs in runs.values():
        places, remotes, ends = evs.get("place", []), evs.get("remote", []), evs.get("end", [])
        admitted = [a for a in evs.get("admit", []) if a.get("pool") == "heavy" and a.get("outcome") == "admitted"]
        shipped = [r for r in remotes if r.get("target") not in (None, "local") and r.get("path_error") != "refused"]
        if places:
            group = "placed_" + str(places[-1].get("decision"))
        elif shipped:
            group = "explicit_remote"
        elif admitted:
            group = "unplaced"
        else:
            continue
        if shipped and group != "placed_local":
            parts = [(shipped[-1].get("probe_ms") or 0) / 1000, *(shipped[-1].get(k) for k in
                                                                  ("upload_s", "start_s", "remote_wait_s"))]
            start = round(sum(parts), 1) if all(number(x) for x in parts) else None
        else:
            start = admitted[-1].get("wait_s") if admitted else None
        run_s = ends[-1].get("run_s") if ends else None
        found = groups.setdefault(group, {"start_s": [], "finish_s": []})
        found["start_s"].append(start)
        found["finish_s"].append(round(start + run_s, 1) if number(start) and number(run_s) else None)
    return {group: {key: spread(values) for key, values in found.items()} for group, found in sorted(groups.items())}


def metrics_summary(events: list[dict], days: bool = True) -> dict:
    """Aggregates of the events; with days, also `by_day`: the same aggregates per UTC day."""
    by = lambda ev: [e for e in events if e.get("ev") == ev]
    admits, ends, remotes, spawns, samples = by("admit"), by("end"), by("remote"), by("spawn"), by("sample")
    places = by("place")
    pools = sorted({e.get("pool") for e in admits if e.get("pool")})
    refused = [e for e in admits if e.get("outcome") != "admitted"]
    return {
        "events": len(events),
        "admit": {pool: {"outcomes": tally(e.get("outcome") for e in admits if e.get("pool") == pool),
                         "wait_s": spread([e.get("wait_s") for e in admits
                                           if e.get("pool") == pool and e.get("outcome") == "admitted"]),
                         # time spent refused: waits that ended admitted or gave up (an immediate refusal is 0)
                         "refused_wait_s": {"sum": round(sum(e.get("wait_s") or 0 for e in admits
                                                             if e.get("pool") == pool), 1),
                                            "n": len([e for e in admits if e.get("pool") == pool
                                                      and (e.get("wait_s") or 0) > 0])}}
                  for pool in pools},
        "refusal_reasons": tally(code for e in refused for code in e.get("reasons") or []),
        "runs": {"placement": tally(e.get("placement") for e in ends),
                 "failed": len([e for e in ends if e.get("exit") not in (0, None)]),
                 "oom": len([e for e in ends if e.get("oom")]),
                 "run_s": spread([e.get("run_s") for e in ends]), "cpu_s": spread([e.get("cpu_s") for e in ends])},
        "remote": {"target": tally(e.get("target") for e in remotes), "pick": tally(e.get("pick") for e in remotes),
                   "path_error": tally(e.get("path_error") for e in remotes),
                   "upload_s": spread([e.get("upload_s") for e in remotes]),
                   "remote_wait_s": spread([e.get("remote_wait_s") for e in remotes])},
        "place": {"decision": tally(e.get("decision") for e in places), "why": tally(e.get("why") for e in places),
                  "fallback": tally(e.get("fallback") for e in places if e.get("decision") == "local"),
                  "runs": run_times(events)},
        "spawn": {"outcomes": tally(e.get("outcome") for e in spawns),
                  "retried": len([e for e in spawns if (e.get("attempt") or 1) > 1]),
                  "since_first_s_started": spread([e.get("since_first_s") for e in spawns
                                                   if e.get("outcome") == "started"])},
        "sample": {"n": len(samples), "cpu_busy_pct": spread([e.get("cpu_busy_pct") for e in samples]),
                   "steal_pct": spread([e.get("steal_pct") for e in samples]),
                   "psi_some_avg60_app": spread([e.get("psi_some_avg60_app") for e in samples]),
                   "psi_some_avg60_host": spread([e.get("psi_some_avg60_host") for e in samples]),
                   "sessions_working": spread([e.get("sessions_working") for e in samples]),
                   "heavy_used": spread([e.get("heavy_used") for e in samples]),
                   "heavy_busy_pct_hour_max": max(heavy_busy_by_hour(samples).values(), default=None)},
        **({"by_day": {day: metrics_summary([e for e in events if str(e.get("ts", ""))[:10] == day], days=False)
                       for day in sorted({str(e.get("ts", ""))[:10] for e in events})}} if days else {}),
    }


def read_events(since: float) -> list[dict]:
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - since))
    events = []
    for path in metrics_files():
        if path.name[8:15] < cutoff[:7]:
            continue
        with path.open(errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and str(event.get("ts", "")) >= cutoff:
                    events.append(event)
    return events


def metrics(args: argparse.Namespace) -> int:
    summary = {"host": HOST, "since": args.since, **metrics_summary(read_events(since_seconds(args.since)))}
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0
    show = lambda d: ", ".join(f"{k} {v}" for k, v in d.items()) or "none"
    num = lambda s: f"p50 {s['p50']}, p90 {s['p90']}, max {s['max']} (n={s['n']})" if s["n"] else "none"
    lines = [f"{HOST}: {summary['events']} events in the last {args.since} "
             f"({', '.join(str(p) for p in metrics_files()) or 'no metrics log yet'})."]
    for pool, info in summary["admit"].items():
        lines.append(f"Admission, {pool}: {show(info['outcomes'])}; wait_s {num(info['wait_s'])}")
    lines.append(f"Refusal reasons: {show(summary['refusal_reasons'])}")
    runs = summary["runs"]
    lines.append(f"Runs: {show(runs['placement'])}; failed {runs['failed']}, OOM {runs['oom']}; "
                 f"run_s {num(runs['run_s'])}; cpu_s {num(runs['cpu_s'])}")
    remote = summary["remote"]
    lines.append(f"Remote: targets {show(remote['target'])}; picks {show(remote['pick'])}; "
                 f"path errors {show(remote['path_error'])}; remote_wait_s {num(remote['remote_wait_s'])}")
    place = summary["place"]
    lines.append(f"Placement: {show(place['decision'])}; why {show(place['why'])}; "
                 f"fallback here {show(place['fallback'])}")
    for group, times in place["runs"].items():
        lines.append(f"  {group}: submit to start, s: {num(times['start_s'])}; to end, s: {num(times['finish_s'])}")
    spawn = summary["spawn"]
    lines.append(f"Spawns: {show(spawn['outcomes'])}; retried {spawn['retried']}; "
                 f"first try to start, s: {num(spawn['since_first_s_started'])}")
    samp = summary["sample"]
    lines.append(f"Samples: {samp['n']}; CPU busy % {num(samp['cpu_busy_pct'])}; steal % {num(samp['steal_pct'])}; "
                 f"agents PSI avg60 % {num(samp['psi_some_avg60_app'])}; "
                 f"sessions working {num(samp['sessions_working'])}")
    print("\n".join(lines))
    return 0


# ---------------------------------------------------------------- install

INSTALLED = HOME / ".local/share/herdr-tools/resource-gate.py"
LINK = HOME / ".local/bin/gate"
BACKUP = ".before-resource-gate"
UNDO = HOME / ".local/share/herdr-tools/resource-gate-undo.md"
UNDO_TEXT = """# Undo the resource gate

Turn it off on this host without uninstalling (hooks and `gate run` then pass everything through):

```sh
gate off "reason"     # gate on   to restore
```

Remove it: this deletes the hook entries it added to every Claude and Codex config and the `gate` command.

```sh
gate uninstall
```

On Linux it also wrote `~/.config/systemd/user/gate.slice` and `gate-background.slice`, which give gated work a low CPU weight. `gate uninstall` leaves them; they do nothing when unused.

It also wrote and enabled `gate-sample.timer` and `gate-sample.service` there, which add one `sample` line a minute to
the metrics log, `~/.local/state/resource-gate/metrics-YYYY-MM.jsonl`. `gate uninstall` disables the timer and keeps
the files. To stop only the sampling: `systemctl --user disable --now gate-sample.timer`.

New agent sessions are refused at CPU pressure `some avg60` of 60% or more, or `some avg10` of 85% or more. To go
back to the earlier rule, `avg10` at 40%, put `"spawn_pressure_window": "avg10", "spawn_pressure_pct": 40` in
`~/.config/resource-gate/config.json`.

In each Codex home it also recorded Codex's approval of the gate's hook in `config.toml`
(`[hooks.state."<home>/hooks.json:pre_tool_use:<n>:0"]`). `gate uninstall` removes those records again.

Each config file it changed was copied once, before the first change, to `<file>.before-resource-gate`.
Leases and the kill switch live in `~/.local/state/resource-gate/` and `~/.config/resource-gate/`.
"""


def config_dirs() -> tuple[list[Path], list[Path]]:
    """Every Claude and Codex config directory on this account, including ai-accounts profiles."""
    claude, codex = [HOME / ".claude"], [HOME / ".codex"]
    for profile in (HOME / ".config/ai-accounts/profiles").glob("*.json"):
        try:
            data = json.loads(profile.read_text())
        except (OSError, ValueError):
            continue
        for key, bucket in (("claude", claude), ("codex", codex)):
            value = data.get(key)
            if isinstance(value, str) and value.startswith("/") and Path(value).is_dir():
                bucket.append(Path(value))
    return list(dict.fromkeys(claude)), list(dict.fromkeys(codex))


HOOK = HOME / ".local/share/herdr-tools/resource-gate-hook"


def hook_script(command: str) -> str:
    """Skip Python for any command that names no heavy tool; Python startup is most of the hook's cost."""
    keywords = sorted({*TOOLS, *PACKAGE_MANAGERS, *RUNNERS, "train", "systemd-run", "hc", "worktree"})
    pattern = "|".join(f"*{word}*" for word in keywords)
    return (f"#!/bin/sh\ninput=$(cat)\ncase $input in\n  {pattern}) ;;\n  *) exit 0 ;;\nesac\n"
            f"printf '%s' \"$input\" | exec {command}\n")


def hook_command() -> str:
    return shlex.quote(str(HOOK))


def hook_entry() -> dict:
    return {"matcher": "Bash", "hooks": [{"type": "command", "command": hook_command(), "timeout": 30}]}


def is_gate_entry(entry: object) -> bool:
    return isinstance(entry, dict) and any(
        isinstance(handler, dict) and "resource-gate" in str(handler.get("command", ""))
        for handler in entry.get("hooks") or [])


def write_config(path: Path, text: str, expected: str | None = None) -> bool:
    """Copy an existing file once to <file>.before-resource-gate, then replace it atomically, keeping its mode.
    With `expected`, nothing is written (False) if the file no longer holds that text: its owner changed it."""
    if path.is_file() and not path.with_name(path.name + BACKUP).exists():
        shutil.copy2(path, path.with_name(path.name + BACKUP))
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)
    os.chmod(staged, mode)
    if expected is not None and (path.read_text() if path.is_file() else "") != expected:
        os.unlink(staged)
        return False
    os.replace(staged, path)
    return True


def edit_hooks(path: Path, add: bool) -> bool:
    """Add or remove the gate's Bash entry. An entry already there is replaced in place, so the hooks after it
    keep their positions, which Codex's trust keys name."""
    path = path.resolve()
    data = json.loads(path.read_text()) if path.is_file() else {}
    data["hooks"] = data.get("hooks") or {}
    entries = data["hooks"].get("PreToolUse") or []
    ours = [index for index, entry in enumerate(entries) if is_gate_entry(entry)]
    kept = [entry for entry in entries if not is_gate_entry(entry)]
    if add:
        kept.insert(ours[0] if ours else len(kept), hook_entry())
    if kept == entries:
        return False
    data["hooks"]["PreToolUse"] = kept
    if not kept:
        del data["hooks"]["PreToolUse"]
    return write_config(path, json.dumps(data, indent=2) + "\n")


# Codex runs a hooks.json handler only when <home>/config.toml holds a [hooks.state."<key>"] table whose
# trusted_hash matches the handler. The key is "<hooks.json path>:<event>:<group index>:<handler index>".
CODEX_EVENT = "pre_tool_use"


def codex_hook_hash(event: str, matcher: str | None, handler: dict) -> str:
    """Codex's trust hash for a hooks.json handler (hook_hash in codex-rs/hooks/src/engine/discovery.rs, as in
    codex-plugin-trust.py): sha256 of the normalized hook as sorted, compact JSON."""
    normalized = {"type": "command", "command": handler["command"],
                  "timeout": handler.get("timeout", 600), "async": handler.get("async", False)}
    identity = {"event_name": event, "hooks": [normalized]}
    if matcher is not None:
        identity["matcher"] = matcher
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def trust_sections(text: str) -> list[tuple[str, int, int, list[str]]]:
    """(key, start, end, non-blank lines after the header) for every [hooks.state."<key>"] table."""
    return [(match.group(1), match.start(), match.end(), [line.strip() for line in match.group(0).splitlines()[1:]
                                                          if line.strip()])
            for match in re.finditer(r'^\[hooks\.state\."([^"\\]+)"\]\n(?:(?!\[).*\n?)*', text, re.M)]


def edit_codex_trust(home: Path, add: bool) -> bool:
    """Record (or remove) Codex's approval of the gate's own hook in <home>/config.toml, as Codex's /hooks
    review would, so a new home runs the gate without a manual approval. Only the gate's exact entry in this
    home's hooks.json is trusted, at its current position. A record the owner set to `enabled = false` is left
    alone. Uninstall removes only records shaped as install writes them."""
    hooks_file = (home / "hooks.json").resolve()
    if '"' in str(hooks_file) or "\\" in str(hooks_file):
        return False  # a key that would need TOML escaping; Codex's review screen still offers the approval
    wanted = hook_entry()
    trusted = f'trusted_hash = "{codex_hook_hash(CODEX_EVENT, wanted["matcher"], wanted["hooks"][0])}"'
    prefix = f"{hooks_file}:{CODEX_EVENT}:"
    key = None
    if add:
        try:
            groups = json.loads(hooks_file.read_text())["hooks"]["PreToolUse"]
        except (OSError, ValueError, KeyError, TypeError):
            groups = []
        if isinstance(groups, list) and wanted in groups:
            key = f"{prefix}{groups.index(wanted)}:0"
    config = home / "config.toml"
    original = config.read_text() if config.is_file() else ""
    text = original
    for section_key, start, end, lines in reversed(trust_sections(text)):
        if section_key == key:
            if trusted in lines or "enabled = false" in lines:
                continue
            # The record of an earlier gate command at this position: it matches no current handler, so it
            # trusts nothing. TOML allows each table once, so the gate's hash replaces its hash.
            kept = [line for line in lines if not line.startswith("trusted_hash")]
            body = text[start:end]
            text = (text[:start] + "\n".join([f'[hooks.state."{key}"]', trusted, *kept])
                    + (body[len(body.rstrip("\n")):] or "\n") + text[end:])
        elif section_key.startswith(prefix) and lines == [trusted]:
            before, after = text[:start], text[end:]
            if not after and before.endswith("\n\n"):
                before = before[:-1]  # the blank line install put before it
            text = before + after
    if key and key not in [section[0] for section in trust_sections(text)]:
        if text and not text.endswith("\n"):
            text += "\n"
        text += ("\n" if text else "") + f'[hooks.state."{key}"]\n{trusted}\n'
    if text == original:
        return False
    if not text and not config.with_name(config.name + BACKUP).exists():
        config.unlink()  # install created it and nothing else was ever in it
        return True
    return write_config(config, text, original)


SAMPLE_TIMER = "gate-sample.timer"


def install_sample_timer() -> list[str]:
    """gate-sample.timer runs `gate sample` every 60 s, at low priority, outside the agents' slice."""
    if not LINUX or not shutil.which("systemctl"):
        return []
    units = {
        "gate-sample.service": "[Unit]\nDescription=gate: one sample event in the metrics log\n\n[Service]\n"
                               f"Type=oneshot\nSlice=gate-background.slice\nNice=10\n"
                               f"ExecStart={shlex.quote(sys.executable)} {shlex.quote(str(INSTALLED))} sample\n",
        SAMPLE_TIMER: "[Unit]\nDescription=gate: a metrics sample every 60 s\n\n[Timer]\nOnBootSec=60\n"
                      "OnUnitActiveSec=60\nAccuracySec=5s\n\n[Install]\nWantedBy=timers.target\n",
    }
    SLICE_DIR.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in units.items():
        path = SLICE_DIR / name
        if not path.is_file() or path.read_text() != text:
            path.write_text(text)
            written.append(str(path))
    if written:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", "--now", SAMPLE_TIMER], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return written


def install(args: argparse.Namespace) -> int:
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    if source != INSTALLED.resolve():
        shutil.copy2(source, INSTALLED)
        INSTALLED.chmod(0o755)
    LINK.parent.mkdir(parents=True, exist_ok=True)
    wrapper = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(INSTALLED))} "$@"\n'
    if not LINK.is_file() or LINK.read_text() != wrapper:
        LINK.write_text(wrapper)
        LINK.chmod(0o755)
    HOOK.write_text(hook_script(f"{shlex.quote(sys.executable)} {shlex.quote(str(INSTALLED))} hook"))
    HOOK.chmod(0o755)
    UNDO.write_text(UNDO_TEXT)
    slices = install_slices()
    timer = install_sample_timer()
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if d.is_dir() and edit_hooks(d / "settings.json", True)]
    for d in (d for d in codex if d.is_dir()):
        changed += [str(d / "hooks.json")] if edit_hooks(d / "hooks.json", True) else []
        changed += [str(d / "config.toml")] if edit_codex_trust(d, True) else []
    print(json.dumps({"installed": str(INSTALLED), "command": str(LINK), "changed": changed, "slices": slices, "timer": timer, "undo": str(UNDO)}))
    return 0


def uninstall(args: argparse.Namespace) -> int:
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if (d / "settings.json").is_file() and edit_hooks(d / "settings.json", False)]
    changed += [str(d / "hooks.json") for d in codex if (d / "hooks.json").is_file() and edit_hooks(d / "hooks.json", False)]
    changed += [str(d / "config.toml") for d in codex if (d / "config.toml").is_file() and edit_codex_trust(d, False)]
    LINK.unlink(missing_ok=True)
    if LINUX and shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", SAMPLE_TIMER], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(json.dumps({"removed_hooks_from": changed, "kept": [str(INSTALLED), str(UNDO)]}))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="gate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("run")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--max-wait", type=float)
    p.add_argument("--name")
    p.add_argument("--pool", choices=["heavy", "narrow", "job"])
    p.add_argument("--remote", metavar="auto|MACHINE")
    p.add_argument("--local", action="store_true", help="run here even when another machine could start it sooner")
    p.add_argument("--net", action="store_true", help=argparse.SUPPRESS)  # always refused, with the reason
    p.add_argument("--time-limit", type=float, metavar="MINUTES", default=settings()["remote_time_limit_minutes"],
                   help="with --remote: end the command after this long")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=run)
    p = sub.add_parser("where", help="where `gate run CMD` would run now, and why; starts nothing")
    p.add_argument("--json", action="store_true")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=where)
    p = sub.add_parser("remote-v2")  # internal destination protocol for `gate run --remote`
    p.add_argument("op", choices=["probe", "prepare", "upload", "start", "exec", "hold", "job", "poll", "stop", "clean"])
    p.add_argument("run_id")
    p.add_argument("extra", nargs="*")
    p.set_defaults(func=remote_side_main)
    p = sub.add_parser("job")
    p.add_argument("name")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=job)
    attempt_help = "the same ID on every retry of one spawn, so the metrics log counts attempts"
    p = sub.add_parser("check")
    p.add_argument("what", choices=["spawn"])
    p.add_argument("--on")
    p.add_argument("--attempt-of", metavar="ID", help=attempt_help)
    p.set_defaults(func=check_spawn)
    p = sub.add_parser("launch-spawn", help="check local host resources and serialize a terminal launch")
    p.add_argument("--attempt-of", metavar="ID", help=attempt_help)
    p.add_argument("--name", required=True)
    p.add_argument("--cwd", required=True)
    p.add_argument("--outlive-parent", action="store_true")
    p.add_argument("agent", choices=["claude", "codex"])
    p.add_argument("task")
    p.set_defaults(func=launch_spawn)
    p = sub.add_parser("wait")
    p.add_argument("what", choices=["spawn"])
    p.set_defaults(func=wait_spawn)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=status)
    p = sub.add_parser("metrics", help="aggregates of this host's metrics log")
    p.add_argument("--since", default="7d", type=lambda text: (since_seconds(text), text)[1])
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=metrics)
    sub.add_parser("sample").set_defaults(func=sample)  # one sample event; gate-sample.timer runs it every 60 s
    for name in ("off", "on"):
        p = sub.add_parser(name)
        p.add_argument("reason", nargs="*")
        p.set_defaults(func=switch)
    for name, func in (("install", install), ("uninstall", uninstall)):
        sub.add_parser(name).set_defaults(func=func)
    if sys.argv[1:2] == ["hook"]:
        try:
            return hook()
        except Exception as exc:  # A broken gate must never block the agent's shell.
            print(f"gate hook error (allowed): {exc}", file=sys.stderr)
            return 0
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

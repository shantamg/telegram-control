#!/usr/bin/env python3
"""Admit heavy agent work only while this host has room, and say who holds it when it does not.

gate status                     host numbers, slot holders, waiters
gate run [--wait] CMD...        run CMD while holding a slot (one argument runs in a shell)
gate run --remote auto|M [--wait] [--mem SIZE] [--needs browser] [--time-limit MIN] CMD...
                                ship this worktree to another machine and run CMD there, sandboxed, in its gate
gate job [--max-lifetime 2h] NAME CMD...            start a long background job in a low-priority slot
gate check spawn [--on M]       exit 75 with the refusal when a new agent session would overload
gate off [REASON] | gate on     kill switch for this host
gate hook                       Claude Code / Codex PreToolUse hook (reads the tool call on stdin)
gate install | gate uninstall   wire or unwire the hooks and the `gate` command on this host
"""
from __future__ import annotations

import argparse
import base64
import fcntl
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
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from typing import Callable

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "resource-gate"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "resource-gate"
OFF = CONFIG / "off"
REFUSED = 75
CONFIG_ERROR = 78  # not REFUSED: a caller that waits for room must not wait on a file that needs fixing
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
    "cpu_pressure_pct": 40.0,
    "load_per_cpu": 1.5,
    "min_mem_available_pct": 10.0,
    "max_disk_used_pct": 90.0,
    "long_hold_minutes": 30,
    "remote_time_limit_minutes": 30,
    "remote_order": [],  # machines `gate run --remote auto` tries in turn; empty: the one with most free slots
    "remote_memory_default": "2G",
    "remote_memory_max": None,  # use physical memory when no ceiling is configured
    "remote_memory_reserve": "2G",  # memory left available for local work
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


class ConfigError(Exception):
    """config.json is there but cannot be used. The gate refuses instead of guessing limits."""


NUMBER_KEYS = ("heavy_slots", "job_slots", "cpu_pressure_pct", "load_per_cpu", "min_mem_available_pct",
               "max_disk_used_pct", "long_hold_minutes", "remote_time_limit_minutes", "remote_tasks_max")
NAME_LIST_KEYS = ("remote_order", "remote_repos")


def gate_off() -> bool:
    try:
        return OFF.exists()
    except OSError as exc:
        raise ConfigError(f"gate: cannot tell whether the gate is off on {HOST}: cannot read {CONFIG} "
                          f"({type(exc).__name__}). Fix that folder; the gate admits nothing until then.") from None


def config_path() -> Path:
    return CONFIG / "config.json"


def defaults_note() -> str | None:
    """Said wherever the gate admits work, so built-in limits are never used silently."""
    if config_path().exists() or config_path().is_symlink():
        return None
    return (f"gate: no {config_path()} on {HOST}; using the built-in limits ({DEFAULTS['heavy_slots']} heavy "
            f"slots, CPU pressure {DEFAULTS['cpu_pressure_pct']:.0f}%, memory {DEFAULTS['min_mem_available_pct']:.0f}% "
            f"available, disk {DEFAULTS['max_disk_used_pct']:.0f}% used).")


def settings() -> dict:
    """The limits. Only a config.json that does not exist means the built-in ones; one that cannot be read,
    parsed or has a value of the wrong kind raises ConfigError, so no work is admitted on guessed limits."""
    path = config_path()
    fix = f"Fix or remove {path}; the gate admits nothing on {HOST} until then."
    try:
        text = path.read_text()
    except FileNotFoundError:
        if path.is_symlink():
            raise ConfigError(f"gate: {path} is a link to a file that does not exist. {fix}") from None
        return dict(DEFAULTS)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"gate: cannot read {path} ({type(exc).__name__}). {fix}") from None
    try:
        loaded = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"gate: {path} is not valid JSON ({exc}). {fix}") from None
    if not isinstance(loaded, dict):
        raise ConfigError(f"gate: {path} must hold a JSON object, not {type(loaded).__name__}. {fix}")
    cfg = {**DEFAULTS, **loaded}
    for key in NUMBER_KEYS:
        value = cfg[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
            raise ConfigError(f"gate: {key} in {path} must be a number, not {value!r}. {fix}")
    for key in NAME_LIST_KEYS:
        value = cfg.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"gate: {key} in {path} must be a list of names, not {value!r}. {fix}")
    for key in ("remote_memory_default", "remote_memory_max", "remote_memory_reserve"):
        if key == "remote_memory_max" and key not in loaded:
            continue
        try:
            if memory_bytes(cfg[key]) < (0 if key == "remote_memory_reserve" else 1):
                raise ValueError()
        except ValueError:
            raise ConfigError(f"gate: {key} in {path} must be a size such as \"2G\", "
                              f"got {cfg[key]!r}. {fix}") from None
    poll, stale = cfg["wait_poll_s"], cfg["stale_wait_s"]
    def positive(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < float("inf")
    if not (positive(poll) and positive(stale) and poll < stale):
        print(f"gate: wait_poll_s {poll!r} and stale_wait_s {stale!r} in {CONFIG / 'config.json'} must be positive "
              f"numbers with wait_poll_s below stale_wait_s; using {DEFAULTS['wait_poll_s']} and "
              f"{DEFAULTS['stale_wait_s']}.", file=sys.stderr)
        cfg["wait_poll_s"], cfg["stale_wait_s"] = DEFAULTS["wait_poll_s"], DEFAULTS["stale_wait_s"]
    return cfg


# ---------------------------------------------------------------- host numbers

def cpu_pressure() -> tuple[float, str] | None:
    """CPU stall share of the user's foreground work. Background jobs live in their own slice."""
    uid = os.getuid()
    for path in (
        f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/cpu.pressure",
        "/proc/pressure/cpu",
    ):
        try:
            line = Path(path).read_text().splitlines()[0]
        except (OSError, IndexError):
            continue
        return float(line.split()[1].split("=")[1]), ("agents" if "app.slice" in path else "host")
    return None


def memory() -> tuple[float, float]:
    """Available memory as (percent, GB)."""
    if LINUX:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0])
        return 100 * info["MemAvailable"] / info["MemTotal"], info["MemAvailable"] / 2**20
    total = physical_memory()
    level = float(subprocess.check_output(["sysctl", "-n", "kern.memorystatus_level"]))
    return level, total * level / 100 / 2**30


def snapshot() -> dict:
    disk = shutil.disk_usage(HOME)
    pressure = cpu_pressure()
    mem_pct, mem_gb = memory()
    return {
        "host": HOST, "cpus": CPUS, "load1": round(os.getloadavg()[0], 2),
        "cpu_pressure_pct": pressure[0] if pressure else None,
        "cpu_pressure_scope": pressure[1] if pressure else None,
        "mem_available_pct": round(mem_pct, 1), "mem_available_gb": round(mem_gb, 1),
        "mem_available_bytes": int(mem_gb * (1 << 30)),
        "disk_used_pct": round(100 * disk.used / disk.total, 1),
    }


def overloads(snap: dict, cfg: dict, pool: str) -> list[str]:
    reasons = []
    if POOLS[pool]["cpu"]:
        if snap["cpu_pressure_pct"] is not None:
            if snap["cpu_pressure_pct"] >= cfg["cpu_pressure_pct"]:
                reasons.append(f"CPU pressure {snap['cpu_pressure_pct']:.0f}% (limit {cfg['cpu_pressure_pct']:.0f}%)")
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


def is_lease(lease: object) -> bool:
    """Whether a state file has the shape lease_record writes, so no reader of a lease has to guard a field."""
    def number(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < float("inf")
    return (isinstance(lease, dict)
            and type(lease.get("pid")) is int and 0 < lease["pid"] < 2 ** 31
            and isinstance(lease.get("pool"), str) and number(lease.get("started"))
            and isinstance(lease.get("terminal"), str)
            and all(isinstance(lease.get(key, ""), str) for key in ("name", "command", "cwd", "source", "job_control"))
            and (lease.get("slot") is None or type(lease["slot"]) is int)
            and ("acquired" not in lease or number(lease["acquired"]))
            and type(lease.get("memory_cap", 0)) is int and lease.get("memory_cap", 0) >= 0)


def leases() -> list[dict]:
    """Live leases. A lease whose process died is reclaimed here."""
    found = []
    for path in sorted(STATE.glob("*.json")):
        if path.name == "remote-memory.json":
            continue
        try:
            lease = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not is_lease(lease):
            continue  # not a lease this gate wrote; the slot itself is held by its lock file, not this record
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


def is_guest(record: dict) -> bool:
    source = record.get("source", "")
    return bool(source) and source.split(":", 1)[0].split("/", 1)[0] != HOST


def take_slot(pool: str, slots: int | None, record: dict, cfg: dict) -> tuple[int | None, list[str]]:
    """Check and reserve memory atomically across run pools, taking a slot when required."""
    STATE.mkdir(parents=True, exist_ok=True)
    # Local admissions must not see a guest's temporary lock on the spare slot.
    locked = pool == "heavy" or record.get("memory_cap")
    with ((STATE / ".heavy-admission.lock").open("a") if locked else nullcontext()) as admission:
        if admission is not None:
            fcntl.flock(admission, fcntl.LOCK_EX)
        return lock_slots(pool, slots, record, cfg)


def lock_slots(pool: str, slots: int | None, record: dict, cfg: dict) -> tuple[int | None, list[str]]:
    guest = pool == "heavy" and is_guest(record)
    if cap := record.get("memory_cap"):
        if reason := memory_refusal(cap, memory_room(cfg, snapshot(), leases())):
            return None, [reason]
    if slots is None:
        record["acquired"] = time.time()
        write_json(STATE / f"{pool}-{record['pid']}.json", record)
        return -1, []
    available = []
    try:
        for slot in range(1, slots + 1):
            fd = os.open(STATE / f"{pool}-{slot}.lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            available.append((slot, fd))
            if guest and len(available) == 1:
                continue
            if guest and local_waiters(leases(), cfg):
                return None, ["local requests are waiting for the host's gate"]
            slot, fd = available[0]
            record["slot"] = slot
            record["acquired"] = time.time()
            write_json(STATE / f"{pool}-{slot}.json", record)
            del available[0]
            return fd, []
    finally:
        for _, fd in available:
            os.close(fd)
    if guest:
        return None, ["the host reserves its last free heavy slot for local work"]
    return None, [f"all {slots} {pool} slots are in use"]


def admit(pool: str, record: dict, cfg: dict) -> tuple[int | None, list[str]]:
    """Return (lock fd or -1 for slotless pools, refusal reasons)."""
    if pool != "spawn":
        stop_orphan_jobs(leases())
    snap = snapshot()
    reasons = overloads(snap, cfg, pool)
    key = POOLS[pool]["slots"]
    guest = pool == "heavy" and is_guest(record)
    if not reasons and key and not guest:
        reasons = queue_reasons(pool, record["pid"], cfg)
    if reasons:
        if cap := record.get("memory_cap"):
            if reason := memory_refusal(cap, memory_room(cfg, snap, leases())):
                reasons.append(reason)
        return None, reasons
    if pool == "spawn":
        return -1, []
    return take_slot(pool, int(cfg[key]) if key else None, record, cfg)


def polling(pid: int, cfg: dict) -> bool:
    """A waiter touches its marker every poll; one that stopped (suspended, hung) must not hold the line."""
    try:
        return time.time() - (STATE / f"wait-{pid}.json").stat().st_mtime < float(cfg["stale_wait_s"])
    except OSError:
        return False


def local_waiters(held: list[dict], cfg: dict) -> int:
    return sum(lease["pool"].startswith("wait:") and not is_guest(lease) and polling(lease["pid"], cfg)
               for lease in held)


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
    started = lease.get("acquired", lease["started"])
    return not lease["pool"].startswith("wait:") and time.time() - started >= float(cfg["long_hold_minutes"]) * 60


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
        elapsed = age(now - lease.get("acquired", lease["started"]))
        lines.append(f"  {slot:<8} {who:<6} {lease['name'][:28]:<28} {elapsed:>6} {flag:<4}  {lease['command'][:70]}")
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
        lines.append(f"  4. In a tooling repo, run it on an idle machine instead:  gate run --remote auto --wait {quoted}")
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


def command_summary(command: str, fingerprint: bool = True) -> str:
    """What a lease shows of a command: the program, up to three allowlisted words, and a fingerprint of the
    whole line, `npm run test fp:0123456789`. The program is kept only if it is installed here (`shutil.which`)
    and its basename matches SUMMARY_PROGRAM, else it is `?`. Leading NAME=value words, wrappers (env, sudo,
    nice, timeout N, ...) and segments such as `cd x` are skipped; a wrapper option the gate does not know gives
    `?`. Words are kept only from SUMMARY_WORDS; `bash -c SCRIPT` keeps `-c` and the script's own summary words;
    echo and printf keep none. The
    fingerprint is the HMAC-SHA256 of the line under this machine's summary_key, first 10 hex digits."""
    key = summary_key() if fingerprint else None
    digest = [f"fp:{hmac.new(key, command.encode('utf-8', 'surrogateescape'), 'sha256').hexdigest()[:10]}"] \
        if key else []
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
    try:
        call = json.load(sys.stdin)
        command = call.get("tool_input", {}).get("command")
    except (ValueError, AttributeError):
        return 0
    if not isinstance(command, str):
        return 0
    kind = classify(command)
    if kind in (None, "gated"):
        return 0
    # From here the command is one the gate decides on. A gate that cannot decide denies it; only a command the
    # gate does not handle passes a broken gate. `gate off` is the way out while the fault is fixed.
    try:
        return decide(kind, command)
    except ConfigError as exc:
        deny(f"{exc}\nThis is {kind} work, and the gate cannot check the host without its limits.")
    except Exception as exc:
        deny(f"gate: cannot check {HOST} for this {kind} command ({type(exc).__name__}: {exc}), so it is refused. "
             f"Fix the gate's state under {STATE} or its config under {CONFIG}; operator kill switch: gate off \"reason\".")
    return 0


def decide(kind: str, command: str) -> int:
    if gate_off():
        return 0
    cfg = settings()
    quoted = shlex.quote(command)
    if kind == "spawn":
        machine = target_host(command)
        if machine:
            try:
                check = subprocess.run([hc_command(), "exec", "--on", machine, REMOTE_CHECK],
                                       capture_output=True, text=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                return 0  # the other machine could not be asked; its own gate still checks the launch
            if check.returncode in (REFUSED, CONFIG_ERROR):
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

def shell_argv(script: str) -> list[str]:
    """Run script with pipefail, so `failing-tests | tail` exits nonzero instead of with tail's 0. bash and zsh
    have the option; where $SHELL is plain sh (or unset), bash is used if installed."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    if os.path.basename(shell) in ("sh", "dash"):
        shell = shutil.which("bash") or shell
    pipefail = ["-o", "pipefail"] if os.path.basename(shell) in ("bash", "zsh") else []
    return [shell, *pipefail, "-c", script]


def command_argv(command: list[str]) -> list[str]:
    if len(command) == 1 and re.search(r"[\s;&|<>$`*?(){}]", command[0]):
        return shell_argv(command[0])
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", command[0]):
        return shell_argv(shlex.join(command))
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
    if args.mem is not None:
        print("gate: --mem requires --remote.", file=sys.stderr)
        return 1
    return run_local(args, command)


def run_local(args: argparse.Namespace, command: list[str],
              retry_remote: Callable[[], Callable[[], int] | None] | None = None,
              *, memory_cap: int | None = None) -> int:
    argv = command_argv(command)
    text = command[0] if len(command) == 1 else shlex.join(command)
    lifetime = getattr(args, "job_lifetime", None)
    if lifetime is None and memory_cap is None and (gate_off() or held_by_ancestor()):
        os.execvp(argv[0], argv)
    scratch = STATE / "jobs"
    if lifetime is not None:
        scratch.mkdir(parents=True, exist_ok=True)
    with (tempfile.TemporaryDirectory(prefix="control-", dir=scratch) if lifetime is not None
          else nullcontext()) as control:
        return run_with_lease(args, argv, text, retry_remote, lifetime, control, memory_cap)


def run_with_lease(args, argv, text, retry_remote, lifetime, control, memory_cap):
    pool = args.pool or ("narrow" if classify(text) == "narrow" else "heavy")
    cfg = settings()
    if defaults_note():
        print(defaults_note(), file=sys.stderr)
    name = args.name or os.path.basename(os.getcwd())
    record = lease_record(pool, name, text)
    cap = os.environ.get("GATE_REMOTE_MEMORY_CAP")
    if pool == "heavy" and record["source"] and cap:
        memory_cap = int(cap)
    if memory_cap is None:
        key = None
        if (STATE / "remote-memory.json").exists() and (project := remote_project(cfg)):
            top, repo = project
            key = memory_history_key(repo, os.path.relpath(os.getcwd(), top), text)
        memory_cap = job_memory_cap(cfg, key)
    record["memory_cap"] = memory_cap
    if control:
        record["job_control"] = Path(control).name
    marker = STATE / f"wait-{record['pid']}.json"
    since = os.environ.pop("GATE_WAIT_SINCE", None)
    try:
        if since and json.loads(marker.read_text())["started"] == float(since):
            record["started"] = float(since)
    except (OSError, ValueError, KeyError):
        pass
    deadline = time.monotonic() + lifetime if control else None
    fd, reasons = admit(pool, record, cfg)
    if fd is None and pool == "heavy" and is_guest(record):
        print(f"gate: heavy work refused on {HOST} because {'; '.join(reasons)}. Run on your own host.",
              file=sys.stderr)
        return REFUSED
    if fd is None and not args.wait:
        print(refusal(pool, reasons, text, cfg), file=sys.stderr)
        return REFUSED
    if fd is None:
        fd = wait_for(pool, record, cfg, reasons, args.max_wait, text, retry_remote, job_deadline=deadline)
        if callable(fd):
            return fd()
        if fd is None:
            return REFUSED
    marker.unlink(missing_ok=True)
    env = {**os.environ, NESTED: f"{pool}-{record['slot']}:{record['pid']}"} if record["slot"] else None
    try:
        if control:
            return supervise_job(argv, env, record, deadline)
        child = subprocess.Popen(low_priority(argv), env=env, preexec_fn=None if LINUX else lambda: os.nice(10))
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, lambda number, _frame: child.send_signal(number))
        code = child.wait()
        return 128 - code if code < 0 else code
    finally:
        path = STATE / (f"{pool}-{record['slot'] or record['pid']}.json")
        path.unlink(missing_ok=True)
        if fd >= 0:
            os.close(fd)


def job_stop_path(record):
    return STATE / "jobs" / record["job_control"] / "orphan"


def stop_orphan_jobs(records):
    jobs = [r for r in records if r.get("terminal") and
            re.fullmatch(r"control-[a-z0-9_]+", r.get("job_control", ""))]
    if not jobs:
        return
    for terminal in {r["terminal"] for r in jobs}:
        try:
            proc = subprocess.run([shutil.which("hc") or hc_command(), "get", terminal, "--json"],
                                  capture_output=True, timeout=3)
            if not proc.returncode or json.loads(proc.stdout or proc.stderr)["error"]["kind"] != "not_found":
                continue
            for record in jobs:
                if record["terminal"] == terminal:
                    try:
                        job_stop_path(record).touch()
                    except FileNotFoundError:
                        pass  # job exited while hc was looking up the holder
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
            continue


def tell_job_holder(record, reason):
    terminal = record["terminal"]
    message = f"gate job {record['name']}: {reason}; ending the job."
    print(message, file=sys.stderr)
    if terminal:
        try:
            subprocess.run([shutil.which("hc") or hc_command(), "send", terminal, message], capture_output=True, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            pass


def supervise_job(argv, env, record, deadline):
    stopping = []
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: stopping.append(number))
    orphan = job_stop_path(record)
    if orphan.exists():
        tell_job_holder(record, "the holder terminal closed")
        return 143
    if time.monotonic() >= deadline:
        tell_job_holder(record, "maximum lifetime expired")
        return 124
    runner = [sys.executable, str(Path(__file__).resolve()), "job-command", *argv]
    child = subprocess.Popen(runner, env=env, start_new_session=True)
    while True:
        # Leave the leader unreaped during shutdown so its group ID cannot
        # be reused before the final signal.
        if stopping or orphan.exists() or time.monotonic() >= deadline:
            reason = ("the runner was stopped" if stopping else "the holder terminal closed"
                      if orphan.exists() else "maximum lifetime expired")
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            kill_at = time.monotonic() + JOB_STOP_GRACE
            tell_job_holder(record, reason)
            time.sleep(max(0, kill_at - time.monotonic()))
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            return 124 if reason == "maximum lifetime expired" else 143
        try:
            code = child.wait(timeout=min(0.2, max(0, deadline - time.monotonic())))
            return 128 - code if code < 0 else code
        except subprocess.TimeoutExpired:
            continue



def job_command(argv):
    """Lead the job's group until the command and its group members have exited."""
    leader = os.getpid()
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda _number, _frame: None)
    code = subprocess.call(argv)
    while True:
        # The process listing runs in its own group. Ignore zombies, which
        # already exited and may wait indefinitely for their parent to reap.
        try:
            listing = subprocess.run(["ps", "-axo", "pid=,pgid=,stat="], capture_output=True,
                                     text=True, timeout=3, check=True, start_new_session=True)
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError):
            time.sleep(0.2)
            continue  # keep the group alive for the supervisor's deadline
        if not any(len(fields) == 3 and fields[0] != str(leader) and fields[1] == str(leader)
                   and not fields[2].startswith("Z") for fields in map(str.split, listing.stdout.splitlines())):
            return 128 - code if code < 0 else code
        time.sleep(0.2)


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
             command: str,
             retry_remote: Callable[[], Callable[[], int] | None] | None = None,
             *, job_deadline: float | None = None) -> int | Callable[[], int] | None:
    marker = STATE / f"wait-{os.getpid()}.json"
    write_json(marker, {**record, "pool": f"wait:{pool}"})
    print(f"gate: waiting on {HOST} because {'; '.join(reasons)}. `gate status` shows the queue.", file=sys.stderr)
    deadline = time.monotonic() + max_wait if max_wait is not None else None
    last_note = time.time()
    loaded = installed_version()
    try:
        while deadline is None or time.monotonic() < deadline:
            poll = float(cfg["wait_poll_s"])
            now = time.monotonic()
            for end in (deadline, job_deadline):
                if end is not None:
                    poll = min(poll, max(0, end - now))
            time.sleep(poll)
            if job_deadline is not None and time.monotonic() >= job_deadline:
                tell_job_holder(record, "maximum lifetime expired while waiting")
                return None
            if deadline is not None and time.monotonic() >= deadline:
                break
            if job_deadline is None and loaded and installed_version() != loaded:
                # A gate update while queued: continue on the installed code, as the same waiter.
                print("gate: the gate was updated while waiting; continuing on the new version.", file=sys.stderr)
                os.environ["GATE_WAIT_SINCE"] = repr(record["started"])
                os.execv(sys.executable, [sys.executable, str(INSTALLED), *sys.argv[1:]])
            marker.touch()  # heartbeat: a stopped waiter stops touching and loses its place (queue_reasons)
            fd, reasons = admit(pool, record, cfg)
            if record.get("job_control") and job_stop_path(record).exists():
                if fd is not None:
                    (STATE / f"{pool}-{record['slot']}.json").unlink(missing_ok=True)
                    os.close(fd)
                tell_job_holder(record, "the holder terminal closed")
                return None
            if fd is not None:
                print(f"gate: admitted after {age(time.time() - record['started'])}.", file=sys.stderr)
                return fd
            if retry_remote and (deadline is None or time.monotonic() < deadline):
                ready = retry_remote()
                if ready is not None and (deadline is None or time.monotonic() < deadline):
                    return ready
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
    while not gate_off():
        reasons = overloads(snapshot(), cfg, "spawn")
        if not reasons:
            return 0
        time.sleep(10)
    return 0


def check_spawn(args: argparse.Namespace) -> int:
    if args.on:
        return subprocess.run([hc_command(), "exec", "--on", args.on, REMOTE_CHECK]).returncode
    if gate_off():
        return 0
    cfg = settings()
    reasons = overloads(snapshot(), cfg, "spawn")
    if reasons:
        print(refusal("spawn", reasons, "", cfg))
        return REFUSED
    return 0


def account_support():
    root = Path(__file__).resolve().parents[1]
    if not (root / "herdr_accounts.py").is_file():
        root = HOME / ".local/share/telegram-control/app"
    sys.path.insert(0, str(root))
    import herdr_accounts
    return herdr_accounts


def account_status(args):
    try:
        status = account_support().named_status(args.account, args.agent)
    except (ValueError, OSError, ImportError, subprocess.SubprocessError) as exc:
        print(f"gate account-status: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(status))
    return 0


def launch_spawn(args: argparse.Namespace) -> int:
    """Serialize local capacity checks through the end of terminal startup."""
    if not re.fullmatch(r"[a-z0-9_-]{1,32}", args.name) or args.name.startswith("-"):
        sys.exit("gate launch-spawn: give a terminal name with letters, numbers, hyphens or underscores")
    if not Path(args.cwd).is_absolute():
        sys.exit("gate launch-spawn: give an absolute working directory")
    if args.task.startswith("-"):
        sys.exit("gate launch-spawn: the task must not begin with an option")
    argv = [hc_command(), "run", "--bg", "--json", "--name", args.name, "--cwd", args.cwd,
            "--label", f"spawned-by={os.environ.get('HC_TERMINAL_ID') or 'cli'}",
            "--outlive-parent" if args.outlive_parent else "--no-parent", args.agent, args.task]
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "spawn.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"gate: another terminal is starting on {HOST}; retry after it starts.", file=sys.stderr)
            return REFUSED
        if gate_off():
            print(f"gate: resource admission is off on {HOST}; restore it before starting a worker.",
                  file=sys.stderr)
            return REFUSED
        cfg = settings()
        if defaults_note():
            print(defaults_note(), file=sys.stderr)
        reasons = overloads(snapshot(), cfg, "spawn")
        if reasons:
            print(refusal("spawn", reasons, "", cfg), file=sys.stderr)
            return REFUSED
        try:
            if args.account or any(value is not None for value in (args.model, args.effort, args.allow_read)):
                launch = account_support().launch_named
                parent = os.environ.get("HC_TERMINAL_ID") or None
                print(json.dumps(launch(args.account, args.agent, args.task, args.name,
                                        args.cwd, parent, args.outlive_parent,
                                        model=args.model, effort=args.effort, allow_read=args.allow_read)))
                code = 0
            else:
                accounts = account_support()
                environ = {k: v for k, v in os.environ.items() if k != accounts.PINNED_HOME}
                accounts.check_launch(args.agent, Path(args.cwd), environ)
                code = subprocess.run(argv, timeout=150).returncode
        except subprocess.TimeoutExpired:
            print(f"gate: launch timed out on {HOST}; check Herdr for the terminal before retrying.",
                  file=sys.stderr)
            return 124
        except (ValueError, OSError, ImportError, subprocess.SubprocessError) as exc:
            print(f"gate launch-spawn: {exc}", file=sys.stderr)
            return 2
        return 128 - code if code < 0 else code


JOB_STOP_GRACE = 30


def job_lifetime(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", value)
    if match:
        seconds = float(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[match[2]]
        if 0 < seconds < float("inf"):
            return seconds
    raise argparse.ArgumentTypeError("use a positive duration, e.g. 90s, 30m or 2h")


def job(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}", args.name) or not command:
        sys.exit("gate job: give a short name (letters, digits, . _ -) and a command")
    settings()  # an unusable config refuses here, not inside the unit where nobody reads it
    inner = [sys.executable, str(Path(__file__).resolve()), "run", "--wait", "--pool", "job",
             "--job-lifetime", str(args.max_lifetime), "--name", args.name, "--", *command]
    if LINUX and shutil.which("systemd-run"):
        unit = f"gate-job-{args.name}"
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--same-dir", f"--unit={unit}",
                        f"--description=gate job {args.name}",  # the default, the command line, goes to the journal
                        "--slice=gate-background.slice",
                        "-p", "Nice=10", "-p", "KillMode=mixed", "-p", "TimeoutStopSec=40",
                        f"--setenv=HC_TERMINAL_ID={os.environ.get('HC_TERMINAL_ID', '')}",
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
    stop_orphan_jobs(held)
    if args.json:
        now = time.time()
        held = [{**{k: v for k, v in lease.items() if k != "job_control"},
                 "age_s": now - lease.get("acquired", lease["started"]), "long": is_long(lease, cfg)} for lease in held]
        print(json.dumps({**snap, "off": gate_off(), "limits": cfg, "leases": held,
                          "overloaded": overloads(snap, cfg, "heavy"),
                          "spawn_overloaded": overloads(snap, cfg, "spawn")}, indent=2))
        return 0
    print(describe(snap) + ".")
    if gate_off():
        print(f"Gate is OFF: {OFF.read_text().strip() or 'no reason given'}  (turn on: gate on)")
    reasons = overloads(snap, cfg, "heavy")
    print("Overloaded: " + "; ".join(reasons) if reasons else "Room for new work.")
    used = {pool: len([l for l in held if l["pool"] == pool]) for pool in ("heavy", "job")}
    print(f"Heavy slots {used['heavy']}/{cfg['heavy_slots']}, background slots {used['job']}/{cfg['job_slots']}.")
    if defaults_note():
        print(defaults_note())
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
REMOTE_BROWSER_ADDRESS_SPACE = 2 << 40  # Chromium reserves virtual space; MemoryMax still caps resident memory.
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
if ! cd "$1/tree/$2"; then
    echo "gate: the caller's directory ($2) is not in the shipped tree" >&2
    exit 1
fi
if [ -n "${4-}" ]; then
    printf '%s' "$4"
fi
# pipefail: `failing-tests | tail` must exit nonzero, not with tail's 0.
if command -v bash >/dev/null 2>&1; then
    exec bash -o pipefail -c "$3"
fi
exec /bin/sh -c "$3"
"""

RUN_ID = re.compile(r"[0-9]{8}T[0-9]{6}-[0-9a-f]{8}")
# Only these /etc entries are visible in the sandbox; /etc also holds service credentials.
SANDBOX_ETC = ["passwd", "group", "hosts", "resolv.conf", "nsswitch.conf", "localtime", "ssl", "ca-certificates",
               "alternatives", "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "os-release", "mime.types"]


def hc_exec(machine: str, argv: list[str], stdin: bytes | None = None, timeout: int = 60,
            *, grace: int = 30) -> subprocess.CompletedProcess:
    command = [hc_command(), "exec", "--json", "--on", machine, "--timeout", str(timeout),
               *(["-i"] if stdin is not None else []), "--", *argv]
    try:
        transport = subprocess.run(command, input=stdin, capture_output=True, timeout=timeout + grace,
                                   stdin=None if stdin is not None else subprocess.DEVNULL)
        if transport.returncode:
            return transport
        result = json.loads(transport.stdout)
        stdout = base64.b64decode(result["stdout"], validate=True)
        stderr = base64.b64decode(result["stderr"], validate=True)
        if result["timed_out"] or result["truncated"]:
            reason = b"hc: remote operation timed out or its output was truncated"
            return subprocess.CompletedProcess(command, 255, b"", stderr + reason)
        code = result["code"]
        if type(code) is not int:
            sig = result.get("signal")
            code = 128 + sig if type(sig) is int else 255
        return subprocess.CompletedProcess(command, code, stdout, stderr)
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as exc:
        return subprocess.CompletedProcess(command, 255, b"", f"hc: {exc}".encode())


def remote_side(machine: str, run_id: str, op: str, *args: str, data: bytes | None = None,
                timeout: int = 60, grace: int = 30) -> subprocess.CompletedProcess:
    """Invoke the destination's installed gate. Keep the transport shell static."""
    return hc_exec(machine, ["sh", "-c", 'exec "$HOME/.local/bin/gate" remote-v2 "$@"',
                             "sh", op, run_id, *args], data, timeout, grace=grace)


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


def memory_room(cfg: dict, snap: dict, held: list[dict]) -> dict:
    return {
        "mem_available_bytes": snap["mem_available_bytes"],
        "mem_reserve_bytes": memory_bytes(cfg["remote_memory_reserve"]),
        "mem_reserved_bytes": sum(lease.get("memory_cap", 0) for lease in held
                                  if not lease["pool"].startswith("wait:")),
        "mem_max_bytes": memory_ceiling(cfg),
    }


def memory_label(size: int) -> str:
    return f"{size / (1 << 30):.3g} GiB" if size >= 1 << 30 else f"{size / (1 << 20):.3g} MiB"


def memory_refusal(cap: int, room: dict) -> str:
    if cap > room["mem_max_bytes"]:
        return f"requested memory cap {memory_label(cap)} exceeds host maximum {memory_label(room['mem_max_bytes'])}"
    available, reserve, reserved = (room[key] for key in
                                    ("mem_available_bytes", "mem_reserve_bytes", "mem_reserved_bytes"))
    if available < cap + reserve + reserved:
        return (f"{memory_label(available)} available, need {memory_label(cap)} for the job plus "
                f"{memory_label(reserve)} desk reserve and {memory_label(reserved)} reserved for active jobs")
    return ""


def probe(machine: str, quick: bool = False) -> tuple[dict | None, str]:
    """(guest-available heavy slots and CPUs, "") or (None, why the machine cannot take a sandboxed run)."""
    done = remote_side(machine, "-", "probe", timeout=3 if quick else 30, grace=0 if quick else 30)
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
    for key in ("mem_available_bytes", "mem_reserve_bytes", "mem_reserved_bytes", "mem_max_bytes"):
        if type(found.get(key)) is not int or found[key] < 0:
            return None, "destination runner does not advertise memory capacity"
    return found, ""


def pick_machine(wanted: str, cap: int, prefer_browser: bool = False, *, quick: bool = False) -> tuple[str | None, str, bool]:
    """Return the machine, explanation and whether local fallback is allowed.

    With `remote_order` set, `auto` takes the first listed machine that has a free heavy slot; without it, the
    machine with the most free heavy slots. For browser jobs, try free hosts advertising Chromium first."""
    listed = settings()["remote_order"] if wanted == "auto" else []
    order = [m for m in listed if m != HOST]
    if listed and not order:
        return None, f"remote_order lists no machine but {HOST}", True
    candidates = order or (machines() if wanted == "auto" else [wanted])
    if candidates is None:
        return None, "could not read the connected machine list", False
    if not candidates:
        return None, "no other machine is connected", True
    with ThreadPoolExecutor(len(candidates)) as pool:
        found = dict(zip(candidates, pool.map(lambda m: probe(m, quick), candidates)))
    usable = {m: info for m, (info, _why) in found.items() if info}
    if not usable:
        return None, "; ".join(f"{m}: {why}" for m, (_info, why) in found.items()), False
    memory_notes = {m: reason for m, info in usable.items() if (reason := memory_refusal(cap, info))}
    if wanted != "auto" and memory_notes:
        return None, f"{wanted}: {memory_notes[wanted]}", False
    usable = {m: info for m, info in usable.items() if m not in memory_notes}
    if not usable:
        notes = "; ".join(f"{m}: {memory_notes.get(m, why)}" for m, (_info, why) in found.items())
        return None, notes, len(memory_notes) == len(candidates)
    if prefer_browser:
        usable = {m: info for m, info in usable.items() if type(info.get("browser")) is bool}
        if not usable:
            return None, "no destination advertises the browser profile", False
        if wanted == "auto":
            browsers = {m: info for m, info in usable.items() if info["browser"] and info["free"] > 0}
            usable = browsers or usable
    if wanted == "auto":
        ranked = order or sorted(usable, key=lambda m: (usable[m]["free"], usable[m]["cpus"]), reverse=True)
        best = next((m for m in ranked if m in usable and usable[m]["free"] > 0), None)
        if best is None:
            notes = []
            for m, (info, why) in found.items():
                if m in usable:
                    why = f"no free heavy slot (0 of {info['heavy_slots']})"
                    if isinstance(info.get("unavailable"), str) and info["unavailable"]:
                        why += f": {info['unavailable']}"
                elif m in memory_notes:
                    why = memory_notes[m]
                elif info:
                    why = "does not advertise the browser profile"
                notes.append(f"{m}: {why}")
            return None, "; ".join(notes), len(usable) + len(memory_notes) == len(candidates)
    else:
        best = max(usable, key=lambda m: (usable[m]["free"], usable[m]["cpus"]))
    selected = usable[best]
    note = f"{best}: {selected['free']} free heavy slot(s) of {selected['heavy_slots']}, {selected['cpus']} CPUs"
    note += f", {memory_label(selected['mem_available_bytes'])} memory available; cap {memory_label(cap)}"
    return best, note, False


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


def remote_project(cfg: dict, *, required: bool = False) -> tuple[Path, str] | None:
    try:
        top = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True, stderr=subprocess.DEVNULL).strip())
        urls = subprocess.check_output(["git", "-C", str(top), "remote", "-v"], text=True,
                                       stderr=subprocess.DEVNULL).split()
    except (OSError, subprocess.CalledProcessError):
        if required:
            sys.exit("gate run --remote: run it inside a git worktree of a tooling repo")
        return None
    allowed = cfg.get("remote_repos", REMOTE_REPOS)
    names = {re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]) for url in urls}
    repo = next((name for name in allowed if name in names), None)
    if repo is None and required:
        sys.exit(f"gate run --remote: only for the tooling repos ({', '.join(allowed)}); {top} is none of them")
    return (top, repo) if repo is not None else None


def worktree_payload() -> tuple[Path, str, bytes]:
    """(top, repo, tar.gz of the working tree): HEAD plus uncommitted changes and new files, without ignored files."""
    top, repo = remote_project(settings(), required=True)
    try:
        files = tree_files(top)
    except (OSError, subprocess.CalledProcessError):
        sys.exit("gate run --remote: could not read the working tree")
    buffer = io.BytesIO()
    if len(files) > REMOTE_TREE_FILES:
        sys.exit("gate run --remote: too many files to ship")
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        expanded = 0
        for name in files:
            member = tar.gettarinfo(str(top / name), arcname=name)
            if member is None or not (member.isfile() or member.issym()):
                sys.exit(f"gate run --remote: unsupported archive entry {name}")
            expanded += member.size
            if expanded > REMOTE_EXPANDED_BYTES:
                sys.exit("gate run --remote: working tree is too large to ship")
            if member.isfile():
                with (top / name).open("rb") as stream:
                    tar.addfile(member, stream)
            else:
                tar.addfile(member)
            if buffer.tell() > REMOTE_TREE_BYTES:
                sys.exit("gate run --remote: compressed working tree is too large to ship")
    if buffer.tell() > REMOTE_TREE_BYTES:
        sys.exit("gate run --remote: compressed working tree is too large to ship")
    return top, repo, buffer.getvalue()


MEMORY_HISTORY_KEYS = 128
MEMORY_HISTORY_SAMPLES = 8


def memory_history_key(repo: str, cwd: str, command: str) -> str | None:
    key = summary_key()
    if key is None:
        return None
    # The repository and relative working directory are stable across worktrees.
    # Keep shell syntax intact. Even whitespace inside a command can change its meaning.
    normalized = "\0".join((repo, cwd, command.strip()))
    return hmac.new(key, normalized.encode("utf-8", "surrogateescape"), "sha256").hexdigest()


def read_memory_history() -> dict | None:
    """Read or quarantine the history while holding .remote-memory.lock."""
    path = STATE / "remote-memory.json"
    limit = 128 * 1024
    try:
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("size limit exceeded")
        depth = 0
        for token in re.finditer(rb'"(?:[^"\\]|\\.)*"|[{}\[\]]', raw):
            if token.group() in (b"{", b"["):
                depth += 1
                if depth > 3:
                    raise ValueError("nesting limit exceeded")
            elif token.group() in (b"}", b"]"):
                depth -= 1
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or len(data) > MEMORY_HISTORY_KEYS or not all(
            re.fullmatch(r"[0-9a-f]{64}", key)
            and isinstance(samples, list) and 0 < len(samples) <= MEMORY_HISTORY_SAMPLES
            and all(isinstance(sample, dict) and set(sample) == {"peak", "oom_cap"}
                    and all(type(value) is int and 0 <= value < 1 << 64 for value in sample.values())
                    for sample in samples)
            for key, samples in data.items()
        ):
            raise ValueError("invalid sample schema")
        return data
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        saved = path.with_name(f"{path.name}.corrupt-{time.time_ns()}")
        try:
            path.rename(saved)
        except OSError as rename_error:
            print(f"gate: invalid memory history; could not set it aside ({type(rename_error).__name__}). "
                  "Using default sizing.", file=sys.stderr)
            return None  # The writer must leave the original in place.
        print(f"gate: invalid memory history ({type(exc).__name__}); saved as {saved.name}. Using default sizing.",
              file=sys.stderr)
        return {}


def job_memory_cap(cfg: dict, key: str | None, *, legacy: bool = False) -> int:
    samples = []
    if key is not None:
        try:
            with (STATE / ".remote-memory.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                samples = (read_memory_history() or {}).get(key, [])
        except OSError as exc:
            print(f"gate: could not lock memory history ({type(exc).__name__}). Using default sizing.", file=sys.stderr)
    # A failed allocation may never have appeared in the peak.
    measured = max((max(sample["peak"], sample["oom_cap"]) for sample in samples), default=0)
    mib = 1 << 20
    target = (measured * 5 + 4 * mib - 1) // (4 * mib) * mib
    default = DEFAULTS if legacy else cfg
    return min(memory_ceiling(cfg), max(memory_bytes(default["remote_memory_default"]), target))


def learn_remote_memory(key: str | None, cap: int, peak: int | None, oom: bool) -> None:
    if key is None or (peak is None and not oom):
        return
    sample = {"peak": peak or 0, "oom_cap": cap if oom else 0}
    try:
        with (STATE / ".remote-memory.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            history = read_memory_history()
            if history is None:
                return
            history[key] = [*history.pop(key, []), sample][-MEMORY_HISTORY_SAMPLES:]
            write_json(STATE / "remote-memory.json", dict(list(history.items())[-MEMORY_HISTORY_KEYS:]))
    except OSError as exc:
        print(f"gate: could not save remote memory history ({exc}).", file=sys.stderr)


def run_remote(args: argparse.Namespace, command: list[str]) -> int:
    text = command[0] if len(command) == 1 else shlex.join(command)
    if args.net:  # bwrap --share-net would share the host's network, EC2 metadata service and role credentials included
        print("gate: remote runs have no network; run locally if a test needs it.", file=sys.stderr)
        return 1
    workspace = worktree_payload()
    top, repo, _ = workspace
    cfg = settings()
    key = memory_history_key(repo, os.path.relpath(os.getcwd(), top), text)
    maximum = memory_ceiling(cfg)
    if args.mem is None:
        cap = job_memory_cap(cfg, key)
    else:
        try:
            cap = memory_bytes(args.mem)
            if not 0 < cap <= maximum:
                raise ValueError()
        except ValueError:
            print(f"gate: --mem must be a positive size up to {memory_label(maximum)}, e.g. 6G.", file=sys.stderr)
            return 1
    machine, note, local_fallback = pick_machine(args.remote, cap, prefer_browser=args.needs == "browser")
    if machine is None and (args.remote != "auto" or not local_fallback or args.mem is not None):
        print(f"gate: cannot run remotely: {note}", file=sys.stderr)
        return 1
    if machine is None:
        def retry_remote() -> Callable[[], int] | None:
            target, detail, _ = pick_machine("auto", cap, prefer_browser=args.needs == "browser", quick=True)
            if target is None:
                return None
            return lambda: ship_remote(args, text, workspace, target, detail, cap, key)

        print(f"gate: no remote run ({note}); trying {HOST}'s gate.", file=sys.stderr)
        return run_local(args, command, retry_remote if args.wait else None, memory_cap=cap)
    return ship_remote(args, text, workspace, machine, note, cap, key)


def ship_remote(args: argparse.Namespace, text: str, workspace: tuple[Path, str, bytes],
                machine: str, note: str, cap: int, history_key: str | None) -> int:
    top, repo, payload = workspace
    run_id = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{os.urandom(4).hex()}"
    terminal = os.environ.get("HC_TERMINAL_ID", "").removeprefix(f"{HOST}/")
    source = f"{HOST}/{terminal}" if re.fullmatch(r"t[0-9a-z]+", terminal) else HOST
    cwd = os.path.relpath(os.getcwd(), top)
    time_limit = settings()["remote_time_limit_minutes"] if args.time_limit is None else args.time_limit
    spec = {"repo": repo, "command": text, "cwd": cwd, "wait": args.wait,
            "limit_s": int(time_limit * 60), "name": f"{repo}@{HOST}", "source": f"{source}:{top}", "memory_cap": cap}
    if args.needs:
        spec["needs"] = args.needs
    spec_data = json.dumps(spec).encode()
    if len(spec_data) > REMOTE_SPEC_BYTES:
        sys.exit("gate run --remote: request is too large")
    where = "its root" if cwd == "." else f"{cwd}/ (the caller's directory, not the root)"
    print(f"gate: running on {note}; shipping {len(payload) // 1024} KB of {top.name}; the command runs in {where}.",
          file=sys.stderr)
    stop = []
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: stop.append(number))
    upload = remote_side(machine, run_id, "prepare")
    prepared = upload.returncode == 0
    for at in range(0, len(payload), UPLOAD_CHUNK):
        if upload.returncode or stop:
            break
        upload = remote_side(machine, run_id, "upload", str(at), data=payload[at:at + UPLOAD_CHUNK], timeout=300)
    if stop:
        if prepared:
            remote_side(machine, run_id, "clean")
        return 128 + stop[0]
    launch = upload if upload.returncode else remote_side(machine, run_id, "start", data=spec_data, timeout=300)
    if launch.returncode:
        detail = launch.stderr.decode(errors="replace").strip() or f"destination operation exited {launch.returncode}"
        print(f"gate: could not start the run on {machine}: {detail}", file=sys.stderr)
        if prepared:
            remote_side(machine, run_id, "clean")
        return 1
    offset, failures, code, stopped_at, pause = 0, 0, None, None, 0.2
    try:
        while code is None:
            if stop and stopped_at is None:
                print(f"gate: stopping the run on {machine}.", file=sys.stderr)
                remote_side(machine, run_id, "stop")
                stopped_at = time.time()
            polled = remote_side(machine, run_id, "poll", str(offset))
            try:
                if polled.returncode:
                    raise ValueError("poll failed")
                state = json.loads(polled.stdout.decode().strip().splitlines()[-1])
                failures = 0
            except (ValueError, IndexError):
                failures += 1
                if failures >= 30:
                    print(f"gate: lost contact with {machine}: {polled.stderr.decode(errors='replace').strip()}", file=sys.stderr)
                    remote_side(machine, run_id, "stop")
                    return 1
                time.sleep(1)
                continue
            data = base64.b64decode(state["data"])
            prelude = state.get("prelude", 0)
            if prelude:
                sys.stderr.buffer.write(data[:prelude])
                sys.stderr.flush()
            if data[prelude:]:
                sys.stdout.buffer.write(data[prelude:])
                sys.stdout.flush()
            offset = state["next"]
            code = state["code"]
            if code is None and stopped_at is not None and time.time() - stopped_at > 30:
                code = 128 + stop[0]
            if code is None and not data:
                time.sleep(pause)
                pause = min(pause * 1.5, 1.0)
            elif data:
                pause = 0.2
        peak = state.get("memory_peak")
        peak = peak if type(peak) is int and peak > 0 else None
        oom = state.get("memory_oom") is True
        if oom:
            measured = memory_label(peak) if peak is not None else "unavailable"
            print(f"gate: memory cap {memory_label(cap)} too small; peak {measured} on {machine}.", file=sys.stderr)
        if oom or (not stop and state.get("started") is True):
            learn_remote_memory(history_key, cap, peak, oom)
        if state.get("started") is False and not stop:
            code = code or 1
            print(f"gate: the command did not start on {machine} (exit {code}).", file=sys.stderr)
            return code
        return 128 + stop[0] if stop else code
    finally:
        remote_side(machine, run_id, "clean")


# The destination runs `remote-v2 OP RUN_ID ...` using its own installation.

def playwright_cache() -> Path | None:
    cache = HOME / ".cache/ms-playwright"
    # A redirected cache must not expose an unrelated host directory.
    return cache if cache.is_dir() and cache.resolve() == cache else None


def sandbox_argv(work: Path, limits: tuple[int, int] | None = None) -> list[str] | None:
    """bwrap, started with an empty environment, with an allowlist of mounts and no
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
             "--dir", str(root), "--ro-bind", str(work / "tree"), str(root / "input")]
    cache = playwright_cache()
    if cache is not None:
        argv += ["--ro-bind", str(cache), str(cache)]
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(cache)
    argv += ["--remount-ro", "/", "--remount-ro", "/dev", "--remount-ro", "/proc", "--chdir", str(root),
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

    def __init__(self, stream, started: Path):
        self.stream = stream
        self.started = started
        self.pipes = selectors.DefaultSelector()
        self.notice = f"\ngate: remote output exceeded the {REMOTE_LOG_BYTES}-byte log limit.\n".encode()
        self.remaining = REMOTE_LOG_BYTES - len(self.notice)
        self.exceeded = False
        self.startup = None
        self.startup_tail = b""

    def start(self, argv, *, marker: str = "", **kwargs):
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, **kwargs)
        self.pipes.register(proc.stdout, selectors.EVENT_READ)
        if marker:
            self.startup = (proc.stdout, marker.encode())
        return proc

    def pump(self, timeout=0):
        events = self.pipes.select(timeout)
        for key, _ in events:
            chunk = os.read(key.fd, 64 << 10)
            if self.startup is not None and self.startup[0] is key.fileobj:
                self.pump_startup(chunk)
            elif chunk:
                self.write(chunk)
            if not chunk:
                self.pipes.unregister(key.fileobj)
                key.fileobj.close()
        return bool(events)

    def pump_startup(self, chunk: bytes) -> None:
        _, marker = self.startup
        data = self.startup_tail + chunk
        prelude, found, output = data.partition(marker)
        if found:
            self.write(prelude)
            self.started.write_text(str(self.stream.tell()))
            self.startup = None
            self.write(output)
        elif chunk:
            # A pipe read can split the sandbox's startup marker across two chunks.
            split = max(0, len(data) - len(marker) + 1)
            self.write(data[:split])
            self.startup_tail = data[split:]
        else:
            self.startup = None
            self.write(data)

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
    spec = json.loads((base / "spec.json").read_text())
    try:
        require_remote_unit(base.name, spec["memory_cap"])
    except (OSError, ValueError) as exc:
        (base / "log").write_text(f"gate: destination unit refused the remote run: {exc}\n")
        publish_remote_exit(base, 1)
        return 1
    (base / "pid").write_text(str(os.getpid()))
    work = base / "work"
    code, holder, log = 1, None, None
    stopped: list[int] = []
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, lambda number, _frame: stopped.append(number))
    try:
        with (base / "log").open("ab") as stream:
            log = RemoteLog(stream, base / "started")
            gate = HOME / ".local/bin/gate"
            argv = [str(gate), "run", "--pool", "heavy", "--name", spec["name"],
                    *(["--wait", "--max-wait", str(REMOTE_MAX_WAIT_S)] if spec["wait"] else []), "--",
                    *installed_remote_command("hold", base.name)]
            env = {**os.environ, "GATE_SOURCE": spec["source"], "GATE_REMOTE_COMMAND": spec["command"],
                   "GATE_REMOTE_MEMORY_CAP": str(spec["memory_cap"])}
            env.pop(NESTED, None)
            holder = log.start(argv, env=env)
            admission = supervise(holder, base, log, stopped, done=(base / "held").exists)
            if admission is not None:
                code = admission or 1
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
            marker = f"\ngate-ready-{os.urandom(16).hex()}\n"
            child = log.start(installed_remote_command("job", base.name, marker), marker=marker)
            code = supervise(child, base, log, stopped,
                             lost=lambda: f"{HOST}'s gate let go of the slot" if holder.poll() is not None else "")
            if code == 124:
                log.write(f"\ngate: the time limit of {spec['limit_s']}s on {HOST} ended the run.\n".encode())
            measurement = unit_memory(base.name)
            write_json(base / "memory.json", measurement)
            if measurement["memory_oom"]:
                code = code or 137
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


def remote_job(base: Path, marker: str) -> int:
    """Run the data-only remote request inside the installed sandbox."""
    spec = json.loads((base / "spec.json").read_text())
    require_remote_unit(base.name, spec["memory_cap"])
    work = base / "work"
    cfg = settings()
    holder = int((base / "held").read_text())
    if gate_off() or not alive(holder) or (base / "release").exists():
        raise ValueError("remote job has no active resource admission")
    address_space = memory_ceiling(cfg)
    if spec.get("needs") == "browser":
        address_space = max(address_space, REMOTE_BROWSER_ADDRESS_SPACE)
    sandbox = sandbox_argv(work, (address_space, int(cfg["remote_tasks_max"])))
    if sandbox is None:
        raise ValueError("no bwrap on this host")
    argv = [*sandbox, "/bin/sh", "-c", SNAPSHOT, "sh", str(REMOTE_JOB_ROOT), spec["cwd"], spec["command"], marker]
    return remote_limit(spec["limit_s"], argv)


def remote_cgroup(run_id: str) -> Path:
    groups = Path("/proc/self/cgroup").read_text().splitlines()
    group = next((line[3:] for line in groups if line.startswith("0::")), "")
    if Path(group).name != f"gate-remote-{run_id}.service":
        raise ValueError("remote job requires its destination systemd unit")
    return Path("/sys/fs/cgroup") / group.lstrip("/")


def require_remote_unit(run_id: str, cap: int) -> None:
    group = remote_cgroup(run_id)
    cfg = settings()
    if (cap > memory_ceiling(cfg) or
            int((group / "memory.max").read_text()) != cap or
            int((group / "pids.max").read_text()) > int(cfg["remote_tasks_max"]) or
            int((group / "memory.swap.max").read_text()) != 0):
        raise ValueError("destination systemd unit lacks the configured job limits")


def unit_memory(run_id: str) -> dict:
    """Read the unit's peak and local OOM counters before systemd collects it."""
    peak, oom = None, False
    try:
        group = remote_cgroup(run_id)
    except (OSError, ValueError):
        return {"memory_peak": peak, "memory_oom": oom}
    try:
        events = dict(line.split() for line in (group / "memory.events.local").read_text().splitlines())
        oom = int(events.get("oom", 0)) > 0 and int(events.get("oom_kill", 0)) > 0
    except (OSError, ValueError):
        pass
    try:
        peak = int((group / "memory.peak").read_text())
    except (OSError, ValueError):
        # Older kernels can lack memory.peak. Ask the user manager while the unit lives.
        try:
            result = subprocess.run(["systemctl", "--user", "show", f"gate-remote-{run_id}.service",
                                     "--property=MemoryPeak", "--value"],
                                    stdin=subprocess.DEVNULL, capture_output=True, timeout=3)
            if result.returncode == 0:
                peak = int(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return {"memory_peak": peak, "memory_oom": oom}


def remote_hold(base: Path) -> int:
    """Run through the host's gate: hold its heavy slot until the runner releases it, ends, or the run dir goes."""
    if gate_off() or not held_by_ancestor():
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
        raise ValueError(f"invalid memory size: {size!r}")
    scale = 1024 ** " KMGT".index(match.group(2).upper() or " ")
    whole, _, fraction = match.group(1).partition(".")
    return int(whole + fraction) * scale // 10 ** len(fraction)


def physical_memory() -> int:
    if LINUX:
        return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]))


def memory_ceiling(cfg: dict) -> int:
    maximum = cfg["remote_memory_max"]
    return physical_memory() if maximum is None else memory_bytes(maximum)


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
    cfg = settings()
    if "memory_cap" not in spec:
        key = None
        if (STATE / "remote-memory.json").exists():
            key = memory_history_key(spec["repo"], str(Path(spec["cwd"])), spec["command"])
        spec["memory_cap"] = job_memory_cap(cfg, key, legacy=True)
    page = os.sysconf("SC_PAGE_SIZE")
    spec["memory_cap"] = (spec["memory_cap"] + page - 1) // page * page
    if reason := memory_refusal(spec["memory_cap"], memory_room(cfg, snapshot(), leases())):
        raise ValueError(reason)
    with (base / "upload.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (base / "spec.json").exists() or not (base / "tree.tgz").is_file():
            raise ValueError("run already started or missing worktree")
        (base / "spec.json").write_text(json.dumps(spec))
        (base / "heartbeat").touch()
    runner = installed_remote_command("exec", base.name)
    unit = ["systemd-run", "--user", "--quiet", "--collect", f"--unit=gate-remote-{base.name}",
            "--slice=gate-background.slice", "-p", "Nice=10",
            "-p", f"RuntimeMaxSec={spec['limit_s'] + REMOTE_MAX_WAIT_S + 120}",
            "-p", f"MemoryMax={spec['memory_cap']}",
            "-p", "MemorySwapMax=0",  # swapping would let the command exceed its resident-memory limit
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
        print(json.dumps({"data": "", "next": offset, "code": 137, "started": False}))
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
    try:
        command_start = int((base / "started").read_text())
    except (OSError, ValueError):
        command_start = None
    prelude = len(data) if command_start is None else min(len(data), max(0, command_start - offset))
    measurement = {}
    if code is not None:
        try:
            measurement = json.loads((base / "memory.json").read_text())
        except (OSError, ValueError):
            pass
    print(json.dumps({"data": base64.b64encode(data).decode(), "next": offset + len(data),
                      "code": code, "started": command_start is not None, "prelude": prelude, **measurement}))
    return 0


def remote_stop(base: Path) -> int:
    try:
        os.kill(int((base / "pid").read_text()), signal.SIGTERM)
    except (OSError, ValueError):
        pass
    return 0


def remote_support_problem() -> str:
    if gate_off():
        return "destination resource gate is off"
    if not LINUX or not shutil.which("systemd-run"):
        return "remote runs require Linux systemd resource controls"
    return sandbox_problem()


def remote_probe() -> int:
    cfg = settings()
    held = leases()
    active = sum(l["pool"] == "heavy" for l in held)
    waiting = local_waiters(held, cfg)
    snap = snapshot()
    reasons = overloads(snap, cfg, "heavy")
    slots = int(cfg["heavy_slots"])
    free = 0 if reasons or waiting else max(0, slots - active - 1)
    if not free:
        waiters = "waiter" if waiting == 1 else "waiters"
        reasons.append(f"{active} of {slots} heavy slots held, {waiting} local {waiters}")
    if slots - active < 2:
        reasons.append("the last free slot is reserved for local work")
    problem = remote_support_problem()
    cache = playwright_cache()
    browser = cache is not None and any(
        binary.is_file() and os.access(binary, os.X_OK)
        for pattern in ("chromium-*/chrome-linux*/chrome",
                        "chromium_headless_shell-*/chrome-headless-shell-linux*/chrome-headless-shell")
        for binary in cache.glob(pattern)
    )
    print(json.dumps({"protocol": 2, "host": HOST, "cpus": CPUS, "heavy_slots": slots,
                      "free": free, "sandbox": not problem, "problem": problem, "bounded_writes": True,
                      "browser": browser, "unavailable": "; ".join(reasons), **memory_room(cfg, snap, held)}))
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
    fields = {"repo", "command", "cwd", "wait", "limit_s", "name", "source"}
    if not isinstance(spec, dict) or set(spec) - {"needs", "memory_cap"} != fields:
        raise ValueError("invalid request fields")
    if "memory_cap" in spec and (type(spec["memory_cap"]) is not int or spec["memory_cap"] <= 0):
        raise ValueError("invalid request field memory_cap")
    if "needs" in spec and spec["needs"] != "browser":
        raise ValueError("invalid request field needs")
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
    if gate_off():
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
            if gate_off():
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
                "job": lambda: remote_job(base, args.extra[0] if args.extra else ""),
                "poll": lambda: remote_poll(base, int(args.extra[0])),
                "stop": lambda: remote_stop(base)}[args.op]()
    except (OSError, ValueError, IndexError) as exc:
        print(f"remote-v2: {exc}", file=sys.stderr)
        return 1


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
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if d.is_dir() and edit_hooks(d / "settings.json", True)]
    for d in (d for d in codex if d.is_dir()):
        changed += [str(d / "hooks.json")] if edit_hooks(d / "hooks.json", True) else []
        changed += [str(d / "config.toml")] if edit_codex_trust(d, True) else []
    print(json.dumps({"installed": str(INSTALLED), "command": str(LINK), "changed": changed, "slices": slices, "undo": str(UNDO)}))
    return 0


def uninstall(args: argparse.Namespace) -> int:
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if (d / "settings.json").is_file() and edit_hooks(d / "settings.json", False)]
    changed += [str(d / "hooks.json") for d in codex if (d / "hooks.json").is_file() and edit_hooks(d / "hooks.json", False)]
    changed += [str(d / "config.toml") for d in codex if (d / "config.toml").is_file() and edit_codex_trust(d, False)]
    LINK.unlink(missing_ok=True)
    print(json.dumps({"removed_hooks_from": changed, "kept": [str(INSTALLED), str(UNDO)]}))
    return 0


def main() -> int:
    if sys.argv[1:2] == ["job-command"]:
        if os.getpgrp() != os.getpid() or len(sys.argv) < 3:
            return 2
        return job_command(sys.argv[2:])
    parser = argparse.ArgumentParser(prog="gate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("run")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--max-wait", type=float)
    p.add_argument("--job-lifetime", type=float, help=argparse.SUPPRESS)
    p.add_argument("--name")
    p.add_argument("--pool", choices=["heavy", "narrow", "job"])
    p.add_argument("--remote", metavar="auto|MACHINE")
    p.add_argument("--mem", metavar="SIZE", help="use this memory cap for a remote job, e.g. 6G")
    p.add_argument("--needs", choices=["browser"],
                   help="use the remote browser profile and prefer free hosts with cached Chromium in auto mode")
    p.add_argument("--net", action="store_true", help=argparse.SUPPRESS)  # always refused, with the reason
    p.add_argument("--time-limit", type=float, metavar="MINUTES",
                   help="with --remote: end the command after this long (default: remote_time_limit_minutes)")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=run)
    p = sub.add_parser("remote-v2")  # internal destination protocol for `gate run --remote`
    p.add_argument("op", choices=["probe", "prepare", "upload", "start", "exec", "hold", "job", "poll", "stop", "clean"])
    p.add_argument("run_id")
    p.add_argument("extra", nargs="*")
    p.set_defaults(func=remote_side_main)
    p = sub.add_parser("job")
    p.add_argument("--max-lifetime", type=job_lifetime, default="2h", metavar="DURATION",
                   help="maximum time including the wait for a slot (default: 2h)")
    p.add_argument("name")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=job)
    p = sub.add_parser("check")
    p.add_argument("what", choices=["spawn"])
    p.add_argument("--on")
    p.set_defaults(func=check_spawn)
    p = sub.add_parser("launch-spawn", help="check local host resources and serialize a terminal launch")
    p.add_argument("--name", required=True)
    p.add_argument("--cwd", required=True)
    p.add_argument("--outlive-parent", action="store_true")
    p.add_argument("agent", choices=["claude", "codex"])
    p.add_argument("task")
    p.add_argument("--account")
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--allow-read")
    p.set_defaults(func=launch_spawn)
    p = sub.add_parser("account-status", help="query the CLI sign-in status for a named profile")
    p.add_argument("account")
    p.add_argument("agent", choices=("claude", "codex"))
    p.set_defaults(func=account_status)
    p = sub.add_parser("wait")
    p.add_argument("what", choices=["spawn"])
    p.set_defaults(func=wait_spawn)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=status)
    for name in ("off", "on"):
        p = sub.add_parser(name)
        p.add_argument("reason", nargs="*")
        p.set_defaults(func=switch)
    for name, func in (("install", install), ("uninstall", uninstall)):
        sub.add_parser(name).set_defaults(func=func)
    if sys.argv[1:2] == ["hook"]:
        try:
            return hook()
        except Exception as exc:  # Before the command is known to be gated, a fault must not block the shell.
            print(f"gate hook error (allowed): {exc}", file=sys.stderr)
            return 0
    args = parser.parse_args()
    try:
        return args.func(args)
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return CONFIG_ERROR


if __name__ == "__main__":
    raise SystemExit(main())

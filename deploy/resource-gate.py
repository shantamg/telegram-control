#!/usr/bin/env python3
"""Admit heavy agent work only while this host has room, and say who holds it when it does not.

gate status                     host numbers, slot holders, waiters
gate run [--wait] [--mem 10G] CMD...   run CMD while holding a slot (one argument runs in a shell)
gate job [--mem 10G] NAME CMD...       start a long background job in a low-priority slot
gate mem-report                 memory peaks of gated runs (p50/p95/max per directory and command)
gate check spawn [--on M]       exit 75 with the refusal when a new agent session would overload
gate off [REASON] | gate on     kill switch for this host
gate hook                       Claude Code / Codex PreToolUse hook (reads the tool call on stdin)
gate install | gate uninstall   wire or unwire the hooks and the `gate` command on this host
"""
from __future__ import annotations

import argparse
import builtins
import collections
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HOME = Path.home()
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / "resource-gate"
CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "resource-gate"
OFF = CONFIG / "off"
REFUSED = 75
REMOTE_CHECK = "[ ! -x ~/.local/bin/gate ] || ~/.local/bin/gate check spawn"
LINUX = sys.platform.startswith("linux")
CPUS = os.cpu_count() or 1
HOST = socket.gethostname().split(".")[0]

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
    # Linux only. `mem_enforce` turns on MemoryMax for pools named here (and for --mem); off, runs are only observed.
    "mem_enforce": False,
    # A run's admission reserve is the smaller of admit_gb and admit_share of RAM (4 and 8 GB on a 32 GB host).
    # A --mem reserve above max_reserve_share of RAM is refused at once instead of waiting at the front of the queue.
    "mem": {"job": "8G", "swap_max": "1G", "admit_gb": {"heavy": 4, "job": 8},
            "admit_share": {"heavy": 0.125, "job": 0.25}, "max_reserve_share": 0.5},
}
# Set on the command a slot holder starts, as "<pool>-<slot>:<holder pid>"; a nested gate inside it runs directly.
NESTED = "GATE_LEASE"


def merged(base: dict, over: dict) -> dict:
    """`over` on top of `base`, merging nested dicts so a partial "mem" section keeps the other defaults."""
    out = dict(base)
    for key, value in over.items():
        both = isinstance(base.get(key), dict) and isinstance(value, dict)
        out[key] = merged(base[key], value) if both else value
    return out


def settings() -> dict:
    try:
        data = json.loads((CONFIG / "config.json").read_text())
    except (OSError, ValueError):
        data = {}
    return config(data if isinstance(data, dict) else {})


def config(data: dict) -> dict:
    """Defaults with `data` on top, the "mem" section parsed (sizes in bytes, admit_gb in GB, shares as fractions).
    A memory setting that does not parse falls back to its default, named in one warning."""
    cfg = merged(DEFAULTS, data)
    bad = [] if isinstance(cfg["mem_enforce"], bool) else ["mem_enforce"]
    cfg["mem_enforce"] = cfg["mem_enforce"] if not bad else False
    cfg["mem"] = parsed_mem(cfg["mem"], bad)
    if bad:
        print(f"gate: ignoring invalid {', '.join(bad)} in {CONFIG}/config.json; using the defaults.", file=sys.stderr)
    return cfg


def optional_size(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(value)
    return mem_size(value)


def gigabytes(value: object) -> float:
    """admit_gb: a plain number, also as a string ("4"), is GB; a size with a unit ("4G", "512M") is converted."""
    if isinstance(value, str):
        unitless = re.fullmatch(r"\s*\d+(\.\d+)?\s*", value)
        return float(value) if unitless else mem_size(value) / 2**30
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(value)
    return float(value)


def fraction(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise ValueError(value)
    return float(value)


MEM_FIELDS = {"job": optional_size, "heavy": optional_size, "narrow": optional_size, "swap_max": optional_size,
              "max_reserve_share": fraction}
MEM_TABLES = {"admit_gb": gigabytes, "admit_share": fraction}


def parsed_mem(mem: object, bad: list[str]) -> dict:
    default = DEFAULTS["mem"]
    if not isinstance(mem, dict):
        bad.append("mem")
        mem = default
    out = {key: checked(parse, mem.get(key), default.get(key), f"mem.{key}", bad) for key, parse in MEM_FIELDS.items()}
    for key, parse in MEM_TABLES.items():
        table = mem.get(key)
        if not isinstance(table, dict):
            bad.append(f"mem.{key}")
            table = default[key]
        out[key] = {pool: checked(parse, value, default[key].get(pool, 0), f"mem.{key}.{pool}", bad)
                    for pool, value in table.items()}
    return out


def checked(parse, value: object, fallback: object, name: str, bad: list[str]):
    try:
        return parse(value)
    except ValueError:
        bad.append(name)
        return parse(fallback)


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


MEMINFO = Path("/proc/meminfo")


def memory() -> tuple[float, int, int]:
    """Available memory as (percent, bytes), and total memory in bytes."""
    if LINUX:
        info = {}
        for line in MEMINFO.read_text().splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0])
        return 100 * info["MemAvailable"] / info["MemTotal"], info["MemAvailable"] * 1024, info["MemTotal"] * 1024
    total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"]))
    level = float(subprocess.check_output(["sysctl", "-n", "kern.memorystatus_level"]))
    return level, int(total * level / 100), total


def snapshot() -> dict:
    disk = shutil.disk_usage(HOME)
    pressure = cpu_pressure()
    mem_pct, mem_available, mem_total = memory()
    return {
        "host": HOST, "cpus": CPUS, "load1": round(os.getloadavg()[0], 2),
        "cpu_pressure_pct": pressure[0] if pressure else None,
        "cpu_pressure_scope": pressure[1] if pressure else None,
        "mem_available_pct": mem_pct, "mem_available_gb": round(mem_available / 2**30, 1),
        "mem_total_gb": round(mem_total / 2**30, 1), "mem_available_bytes": mem_available, "mem_total_bytes": mem_total,
        "disk_used_pct": round(100 * disk.used / disk.total, 1),
    }


def mem_size(text: str | int) -> int:
    """Bytes in a size such as 8G, 1.5G, 512M or a plain byte count (binary units, as systemd reads them)."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGT]?)(?:i?B)?", str(text).strip(), re.IGNORECASE)
    if not match:
        raise ValueError(f"not a memory size: {text!r} (use e.g. 10G or 512M)")
    return int(float(match.group(1)) * 1024 ** "_KMGT".index(match.group(2).upper() or "_"))


def mem_request(text: str) -> int:
    """argparse type for --mem: a size above 0. (mem.swap_max may be 0; a run's limit and reserve may not.)"""
    try:
        size = mem_size(text)
    except ValueError:
        size = 0
    if size <= 0:
        raise argparse.ArgumentTypeError(f"--mem must be a size above 0, such as 10G (got {text!r})")
    return size


def fmt_size(size: int) -> str:
    if size < 2**30:
        return f"{size / 2**20:.0f}M"
    return f"{round(size / 2**30, 1):g}G"


def reserve_bytes(cfg: dict, pool: str, requested: int | None, total: int) -> tuple[int, str]:
    """Free memory a new run of the pool needs before admission (Linux only), and where that number comes from:
    --mem, else the smaller of mem.admit_gb and mem.admit_share of RAM, so small hosts are not refused outright."""
    if not LINUX:
        return 0, ""
    if requested:
        return requested, "--mem"
    fixed = int(cfg["mem"]["admit_gb"].get(pool, 0) * 2**30)
    share = cfg["mem"]["admit_share"].get(pool, 0)
    if share and total * share < fixed:
        return int(total * share), f"{share * 100:g}% of {total / 2**30:.1f} GB RAM"
    return fixed, f"mem.admit_gb.{pool}"


def tenths_gb(size: int, rounding) -> float:
    """GB to one decimal, rounded down or up, so a refusal never shows the available amount at or above the reserve."""
    return rounding(round(size / 2**30 * 10, 6)) / 10


def never_fits(cfg: dict, pool: str, requested: int | None) -> str | None:
    """A reserve no wait can meet would hold the front of the queue forever; refuse it before queueing."""
    if not LINUX:
        return None
    total = memory()[2]
    reserve, source = reserve_bytes(cfg, pool, requested, total)
    share = (cfg["mem"]["max_reserve_share"] or 1.0) if requested else 1.0
    if reserve >= total:
        why = f" and the host has {fmt_size(total)} in all, so it could never start"
    elif reserve > total * share:
        why = (f", more than mem.max_reserve_share ({share * 100:g}%) of the host's {fmt_size(total)}, so it would hold "
               "the front of the queue until almost all memory is free")
    else:
        return None
    less = (f"Ask for less with --mem, at most {fmt_size(int(total * share))}" if requested
            else f"Lower {source} in {CONFIG}/config.json")
    return (f"gate: {pool} work refused on {HOST}: it reserves {fmt_size(reserve)} of memory ({source}){why}.\n"
            f"Options:\n  1. {less}.\n"
            "  2. Run it on a host with more memory; check it first:  hc exec --on <machine> gate status")


def overloads(snap: dict, cfg: dict, pool: str, requested: int | None = None) -> list[str]:
    reasons = []
    if POOLS[pool]["cpu"]:
        if snap["cpu_pressure_pct"] is not None:
            if snap["cpu_pressure_pct"] >= cfg["cpu_pressure_pct"]:
                reasons.append(f"CPU pressure {snap['cpu_pressure_pct']:.0f}% (limit {cfg['cpu_pressure_pct']:.0f}%)")
        elif snap["load1"] >= cfg["load_per_cpu"] * CPUS:
            reasons.append(f"load {snap['load1']} on {CPUS} CPUs (limit {cfg['load_per_cpu'] * CPUS:.0f})")
    if snap["mem_available_pct"] < cfg["min_mem_available_pct"]:
        shown = math.floor(round(snap["mem_available_pct"] * 10, 6)) / 10
        reasons.append(f"memory {shown:g}% available (limit {cfg['min_mem_available_pct']:g}%)")
    reserve, source = reserve_bytes(cfg, pool, requested, snap["mem_total_bytes"])
    if reserve and snap["mem_available_bytes"] < reserve:
        reasons.append(f"memory {tenths_gb(snap['mem_available_bytes'], math.floor):.1f} GB available "
                       f"(a new {pool} run reserves {tenths_gb(reserve, math.ceil):g} GB, {source})")
    if snap["disk_used_pct"] >= cfg["max_disk_used_pct"]:
        reasons.append(f"disk {snap['disk_used_pct']:.0f}% used (limit {cfg['max_disk_used_pct']:.0f}%)")
    return reasons


def describe(snap: dict) -> str:
    pressure = ""
    if snap["cpu_pressure_pct"] is not None:
        pressure = f"CPU pressure {snap['cpu_pressure_pct']:.0f}% ({snap['cpu_pressure_scope']}), "
    return (f"{snap['host']}: {pressure}load {snap['load1']} on {snap['cpus']} CPUs, "
            f"{tenths_gb(snap['mem_available_bytes'], math.floor):.1f} GB memory available "
            f"({math.floor(round(snap['mem_available_pct'] * 10, 6)) / 10:g}%), "
            f"disk {snap['disk_used_pct']:.0f}% used")


# ---------------------------------------------------------------- command summaries

# A command is stored and shown only as a summary built from fixed word lists, never with an argument's value.
# PROGRAMS through summarize are a byte-identical copy of deploy/runaway-watch.py's block, so both describe a
# command alike while each installs as one file; change both together (tests/test_resource_gate.py compares their
# source and output when both are in the checkout).
PROGRAMS = frozenset((
    "npm", "npx", "pnpm", "pnpx", "yarn", "bun", "bunx", "node", "deno", "tsx", "ts-node",
    "python", "python3", "pip", "pip3", "uv", "uvx", "poetry", "pipx", "pytest", "ruby", "perl", "bundle", "rake",
    "playwright", "jest", "vitest", "mocha", "tsc", "eslint", "prettier", "biome", "vite", "webpack", "esbuild",
    "next", "turbo", "nx", "cargo", "rustc", "go", "make", "cmake", "ninja", "gcc", "g++", "cc", "clang", "java",
    "gradle", "mvn", "dotnet", "swift", "xcodebuild", "git", "docker", "podman", "bash", "sh", "zsh", "dash", "fish",
    "env", "nice", "timeout", "nohup", "xargs", "sudo", "gate", "herdr", "claude", "codex", "sleep", "blender",
    "ffmpeg", "rg", "grep", "find", "tar", "rsync", "curl", "wget", "ssh", "psql", "postgres", "redis-server",
))
VERBS = frozenset((
    "run", "run-script", "test", "build", "install", "i", "ci", "add", "remove", "update", "upgrade", "sync", "check",
    "lint", "exec", "x", "dlx", "start", "dev", "serve", "watch", "format", "fmt", "typecheck", "compile", "bench",
    "clippy", "vet", "generate", "preview", "deploy", "clean", "job", "status", "compose", "up", "down", "pull",
    "push", "fetch", "clone", "render", "train",
))
SHELL_SPACE = re.compile(r"[ \t\n]+")  # only these split a one-string command; nothing else is parsed


def summarize(argv, comm: str = "") -> str:
    """`program [verb] (+N args)` built only from the fixed lists above, so no argument, path, option or other free
    text can ever appear: the program is argv[0]'s last path part if it is in PROGRAMS, else "other"; the next
    argument is shown if it is in VERBS; the rest are only counted. argv[0] is split at spaces, tabs and newlines
    first, so a one-string command or a process title counts its words. Without a command line, `[comm]` if comm
    is in PROGRAMS, else `[other]`."""
    words = [word for word in SHELL_SPACE.split(argv[0]) if word] + list(argv[1:]) if argv else []
    if not words:
        return f"[{comm if comm in PROGRAMS else 'other'}]"
    program = words[0].rpartition("/")[2]
    shown = [program if program in PROGRAMS else "other"]
    if len(words) > 1 and words[1] in VERBS:
        shown.append(words[1])
    hidden = len(words) - len(shown)
    return " ".join(shown) + (f" (+{hidden} arg{'s' if hidden != 1 else ''})" if hidden else "")


CMDLINE_MAX_BYTES = 4096  # of a command line; the rest is never read
PROC = Path("/proc")


def command_summary(command: list[str]) -> str:
    """A gated run's command as stored and shown (see summarize); of a one-string command only its first 4 KB."""
    return summarize([command[0][:CMDLINE_MAX_BYTES]] if len(command) == 1 else command)


# What summarize writes: `[name]`, or `program [verb] [(+N args)]` with "1 arg" singular.
SUMMARY_SHAPE = re.compile(r"\[(?P<comm>[^\]]*)\]"
                           r"|(?P<program>\S+)(?: (?P<verb>\S+))?(?: \(\+(?:1 arg|(?!1 )[1-9][0-9]* args)\))?")


def listed(summary: object) -> bool:
    """Whether a stored summary is made only of listed words and a count, as summarize writes one."""
    match = SUMMARY_SHAPE.fullmatch(summary) if isinstance(summary, str) else None
    if not match:
        return False
    names = PROGRAMS | {"other"}
    if match["comm"] is not None:
        return match["comm"] in names
    return match["program"] in names and match["verb"] in (None, *VERBS)


def summary_of(record: dict) -> str:
    """A lease's, wait marker's or memory.jsonl line's summary. One written by an older gate holds its command
    (pattern-redacted at most), or a summary from builds a0c270e..e99b73d that could name a script or an option;
    those are summarized again from the stored command here, or shown as "other", and never shown as they were."""
    summary, command = record.get("summary"), record.get("command")
    if listed(summary):
        return summary
    return command_summary([str(command)]) if command else "other"


def proc_argv(pid: int) -> list[str] | None:
    """A process's argv from the first 4 KB of /proc/<pid>/cmdline; None when it cannot be read (gone, macOS)."""
    try:
        with (PROC / str(pid) / "cmdline").open("rb") as stream:
            raw = stream.read(CMDLINE_MAX_BYTES)
    except OSError:
        return None
    return [part for part in raw.decode("utf-8", "replace").split("\0") if part]


def process_summary(pid: int, comm: str = "") -> str:
    """Another process's command as a summary (see summarize): its argv from the first 4 KB of /proc/<pid>/cmdline
    on Linux, else (macOS, or /proc unreadable) `[comm]` from the `comm` given, ps's `ucomm`: the kernel's short
    process name, which a process title cannot change."""
    argv = proc_argv(pid) if LINUX else None
    if argv is not None:
        try:
            comm = (PROC / str(pid) / "comm").read_text().strip()
        except OSError:
            pass
    return summarize(argv or [], comm)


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
    """Live leases, each with its command summary (see summary_of) and never a command. A lease whose process
    died is reclaimed here."""
    found = []
    for path in sorted(STATE.glob("*.json")):
        try:
            lease = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not (isinstance(lease, dict) and type(lease.get("pid")) is int):
            continue
        if alive(lease["pid"]):
            found.append({**{key: value for key, value in lease.items() if key not in ("command", "command_file")},
                          "terminal": terminal_id(lease.get("terminal")), "summary": summary_of(lease)})
            continue
        try:
            if json.loads(path.read_text())["pid"] == lease["pid"]:
                path.unlink()
                log_lost_gate(lease)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    sweep_command_files()
    return found


def private_dir(path: Path) -> None:
    """Create a state directory (and STATE above it) readable only by this account; an existing one is kept as is."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def write_json(path: Path, data: dict) -> None:
    private_dir(path.parent)
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    os.replace(staged, path)


def lease_record(pool: str, name: str, summary: str, slot: int | None = None) -> dict:
    """A lease or wait marker. `command` repeats the summary for an older gate, which reads lease["command"]
    (a rollback must not crash on these files); it is never the command itself."""
    return {
        "pool": pool, "slot": slot, "pid": os.getpid(), "terminal": terminal_id(os.environ.get("HC_TERMINAL_ID")),
        "name": name, "summary": summary, "command": summary, "cwd": os.getcwd(), "started": time.time(),
    }


def take_slot(pool: str, slots: int, record: dict) -> int | None:
    """Hold one of the pool's slot locks. The kernel releases it when this process dies."""
    private_dir(STATE)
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
    reasons = overloads(snapshot(), cfg, pool, record.get("mem_request"))
    if reasons:
        return None, reasons
    key = POOLS[pool]["slots"]
    reasons = queue_reasons(pool, record["pid"]) if key else []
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


STALE_WAIT_S = 30


def polling(pid: int) -> bool:
    """A waiter touches its marker every poll; one that stopped (suspended, hung) must not hold the line."""
    try:
        return time.time() - (STATE / f"wait-{pid}.json").stat().st_mtime < STALE_WAIT_S
    except OSError:
        return False


def queue_reasons(pool: str, pid: int) -> list[str]:
    """Waiters are admitted oldest first, so a request is refused while anyone older waits for the pool."""
    waiting = sorted((lease for lease in leases() if lease["pool"] == f"wait:{pool}"
                      and (lease["pid"] == pid or polling(lease["pid"]))),
                     key=lambda lease: (lease["started"], lease["pid"]))
    pids = [lease["pid"] for lease in waiting]
    ahead = pids.index(pid) if pid in pids else len(pids)
    if not ahead:
        return []
    head = [reason for reason in waiting[0].get("reasons", [])
            if "slots are in use" not in reason and "earlier request" not in reason]
    what = f"to start {pool} work (first in line: {'; '.join(head)})" if head else f"for a {pool} slot"
    return [f"{ahead} earlier {'request is' if ahead == 1 else 'requests are'} waiting {what}"]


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
    """One line per lease; a memory column appears when any lease's scope reports memory.current."""
    now = time.time()
    used = {lease["pid"]: lease_memory(lease) for lease in held}
    shown = any(size is not None for size in used.values())
    lines = []
    for lease in sorted(held, key=lambda item: (item["pool"], item.get("slot") or 0, item["started"])):
        slot = f"{lease['pool']}-{lease['slot']}" if lease.get("slot") else lease["pool"]
        who = lease["terminal"] or f"pid {lease['pid']}"
        flag = "LONG" if is_long(lease, cfg) else ""
        size = used[lease["pid"]]
        mem = f" {fmt_size(size) if size is not None else '':>6}" if shown else ""
        lines.append(f"  {slot:<8} {who:<6} {lease['name'][:28]:<28} {age(now - lease['started']):>6} {flag:<4}{mem}  {lease['summary'][:70]}")
    return lines


def long_note(held: list[dict], cfg: dict) -> str | None:
    long = [lease["terminal"] or f"pid {lease['pid']}" for lease in held if is_long(lease, cfg)]
    if not long:
        return None
    return f"LONG: held over {cfg['long_hold_minutes']}m (long_hold_minutes) by {', '.join(long)}; ask whether it is nearly done."


def busiest() -> list[str]:
    """Top CPU users as command summaries, with their Herdr terminal or systemd unit when this account can see it."""
    try:
        # ucomm, not comm: on macOS comm is the process title, which can carry the arguments.
        out = subprocess.check_output(["ps", "-A", "-o", "pid=,pcpu=,ucomm="], text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        try:
            pid, cpu = int(parts[0]), float(parts[1].replace(",", "."))
        except (IndexError, ValueError):
            continue
        if cpu >= 30 and pid != os.getpid():
            rows.append((cpu, pid, parts[2].strip() if len(parts) == 3 else ""))
    lines = []
    for cpu, pid, comm in sorted(rows, reverse=True)[:5]:
        owner = ""
        if LINUX:
            try:
                env = (PROC / str(pid) / "environ").read_bytes().split(b"\0")
                terminal = terminal_id(next((item[15:].decode("utf-8", "replace") for item in env
                                             if item.startswith(b"HC_TERMINAL_ID=")), ""))
                unit = (PROC / str(pid) / "cgroup").read_text().strip().rsplit("/", 1)[-1]
                owner = f"terminal {terminal}" if terminal else unit
            except OSError:
                owner = "another account"
        lines.append(f"  {cpu:5.0f}% pid {pid:<8} {owner:<28} {process_summary(pid, comm)[:70]}")
    return lines


QUEUE_AGAIN = "To queue instead, run the same gate command again with --wait added (keep any --mem)."
WAIT_LONGER = "To keep waiting, run the same gate command again with a longer --max-wait, or without it."


def refusal(pool: str, reasons: list[str], command: str, cfg: dict, first: str | None = None) -> str:
    """`first`: option 1 in words, for a request that came from a gate command (it is not rebuilt). `command` is
    shown only in the hook's option 1, to the agent that typed it."""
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
        lines.append(f"  1. {first}" if first else f"  1. Wait; it starts as soon as the host has room:  gate run --wait {quoted}")
        lines.append("  2. Run something narrower, such as one test file:  gate run 'npx jest path/to/one.test.ts'")
    long = {lease["terminal"] for lease in held if is_long(lease, cfg)}
    holders = sorted({lease["terminal"] for lease in held if lease["terminal"]}, key=lambda t: (t not in long, t))
    if holders:
        lines.append(f"  3. Ask a holder whether it is nearly done:  hc send {holders[0]} \"<question>\"")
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
            check = subprocess.run(["hc", "exec", "--on", machine, REMOTE_CHECK],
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
        reasons = queue_reasons("heavy", os.getpid())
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
    if args.command_file:
        path = job_command_file(args.command_file)
        if path is None:
            sys.exit("gate run: --command-file takes only a command file that gate job wrote")
        # TERM, HUP or QUIT while it waits must still reach the finally below; once the command runs TERM and HUP
        # are forwarded. A signal this process inherited as ignored (nohup) stays ignored.
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
            if signal.getsignal(signum) != signal.SIG_IGN:
                signal.signal(signum, exit_on_signal)
        try:
            hold(path)
            return gated_run(args, job_command(path), path)
        finally:
            try:
                path.unlink(missing_ok=True)  # an exec (waiter re-exec after an update) skips this and keeps it
            except OSError:
                pass
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        sys.exit("gate run: give a command")
    return gated_run(args, command, None)


def exit_on_signal(number: int, _frame) -> None:
    raise SystemExit(128 + number)


JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}")
COMMAND_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}\.[A-Za-z0-9_]+\.cmd")  # <job name>.<random>.cmd


def job_command_file(text: object) -> Path | None:
    """`text` resolved, if it names a command file as gate job writes one: a regular file (not a symlink)
    STATE/jobs/<name>.<random>.cmd. Nothing else is read or ever deleted as one."""
    if not isinstance(text, str) or not text:
        return None
    path = Path(text)
    try:
        if not COMMAND_FILE.fullmatch(path.name) or not stat.S_ISREG(path.lstat().st_mode):
            return None
        resolved = path.resolve()
        return resolved if resolved.parent == (STATE / "jobs").resolve() else None
    except (OSError, RuntimeError):
        return None


COMMAND_FILE_GRACE = 60  # seconds a command file may wait, unheld, for its inner run to start


def hold(path: Path) -> None:
    """Hold the command file's flock for the rest of this process's life (the descriptor is never closed and is
    not inherited by the command), so a sweep knows its run is alive."""
    try:
        fcntl.flock(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), fcntl.LOCK_EX)
    except OSError:
        pass  # job_command then reports the missing file


def sweep_command_files() -> None:
    """Remove the job command files no run holds (see hold) that are older than COMMAND_FILE_GRACE: their run
    died, however it died (killed outright, with the gate off, before it wrote a lease, or after an exec to a
    gate that does not hold them), or never started."""
    try:
        candidates = list((STATE / "jobs").glob("*.cmd"))
    except OSError:
        return
    for candidate in candidates:
        path = job_command_file(str(candidate))
        if path is None:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            if time.time() - os.fstat(fd).st_mtime >= COMMAND_FILE_GRACE:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                path.unlink()
        except OSError:
            pass
        finally:
            os.close(fd)


def job_command(path: Path) -> list[str]:
    """The command `gate job` wrote for its inner run (see job)."""
    try:
        command = json.loads(path.read_text())
    except (OSError, ValueError):
        command = None
    if not (isinstance(command, list) and command and all(isinstance(arg, str) for arg in command)):
        sys.exit(f"gate run: no command in {path}; start the job again with gate job")
    return command


def run_directly(argv: list[str], private: bool) -> int:
    """Run argv without the gate. A job's command stays a child instead of replacing this process, whose argv
    journald records with the unit's output, and so that the job's command file is removed after it."""
    try:
        if not private:
            os.execvp(argv[0], argv)
        return shell_code(run_forwarded(argv, []))
    except OSError as error:
        return not_started(error)


def not_started(error: OSError) -> int:
    """A command whose program could not be started exits as in a shell: 127 when it is missing, else 126. The
    message names no path."""
    missing = isinstance(error, (FileNotFoundError, NotADirectoryError))
    print("gate: program not found" if missing else "gate: program cannot be run", file=sys.stderr)
    return 127 if missing else 126


def gated_run(args: argparse.Namespace, command: list[str], command_file: Path | None) -> int:
    """`command_file` is a job's (see job); the lease records its path, never its command."""
    argv = command_argv(command)
    text = command[0] if len(command) == 1 else shlex.join(command)
    private = command_file is not None
    if OFF.exists() or held_by_ancestor():
        return run_directly(argv, private)
    pool = args.pool or ("narrow" if classify(text) == "narrow" else "heavy")
    cfg = settings()
    name = args.name or os.path.basename(os.getcwd())
    record = {**lease_record(pool, name, command_summary(command)), "mem_request": args.mem, "caller": os.getppid(),
              "command_file": str(command_file) if command_file else None}
    impossible = never_fits(cfg, pool, args.mem)
    if impossible:
        print(impossible, file=sys.stderr)
        return REFUSED
    marker = STATE / f"wait-{record['pid']}.json"
    since = os.environ.pop("GATE_WAIT_SINCE", None)
    try:
        if since and (queued := json.loads(marker.read_text()))["started"] == float(since):
            record.update(started=float(since), caller=queued.get("caller", record["caller"]))
    except (OSError, ValueError, KeyError):
        pass
    fd, reasons = admit(pool, record, cfg)
    if fd is None and not args.wait:
        print(refusal(pool, reasons, "", cfg, QUEUE_AGAIN), file=sys.stderr)
        return REFUSED
    if fd is None:
        fd = wait_for(pool, record, cfg, reasons, args.max_wait)
        if fd is None:
            return REFUSED
        if fd == TURNED_OFF:
            return run_directly(argv, private)
    marker.unlink(missing_ok=True)
    env = {**os.environ, NESTED: f"{pool}-{record['slot']}:{record['pid']}"} if record["slot"] else None
    sidecar = STATE / "scopes" / f"{record['pid']}.json"
    try:
        sidecar.unlink(missing_ok=True)  # one left by an earlier process with this pid must not be read as ours
    except OSError:
        pass
    try:
        launch, limit = low_priority(argv, pool, run_limit(cfg, pool, args.mem), sidecar, cfg["mem"]["swap_max"],
                                     description("run"))
        if limit:
            print(f"gate: memory limit {fmt_size(limit)} applied.", file=sys.stderr)
        started = time.time()
        received: list[dict] = []
        try:
            code = shell_code(run_forwarded(launch, received, setup=(lambda: None) if LINUX else lambda: os.nice(10),
                                            env=env))
        except OSError as error:
            code = not_started(error)
        if launch is argv:
            return code
        return finish_run(record, sidecar, code, started, limit, received, os.getppid() != record["caller"])
    finally:
        release(pool, record["pid"])
        if fd >= 0:
            os.close(fd)  # frees the slot's flock now, not at exit


def release(pool: str, pid: int) -> None:
    for path in (STATE / f"{pool}-{pid}.json", *STATE.glob(f"{pool}-*.json")):
        try:
            if json.loads(path.read_text()).get("pid") == pid:
                path.unlink()
        except (OSError, ValueError):
            pass


# Heavy work runs below the agents and Herdr, so they keep the CPU under contention.
SLICES = {"gate.slice": 20, "gate-background.slice": 10}
SLICE_DIR = HOME / ".config/systemd/user"


def run_forwarded(argv: list[str], received: list[dict], on_signal=lambda: None, setup=lambda: None,
                  wait=getattr(signal, "sigtimedwait", None), **popen) -> int:
    """Run argv with INT, TERM and HUP forwarded to it and return its exit status; it starts with the signal mask
    this process had. With `wait` (sigtimedwait, Linux) the signals stay blocked here for good: a thread takes
    each one, forwards it, appends its sender to `received` and calls on_signal, and ends when the child exits.
    Without it, or if that thread cannot start or dies, handlers forward them instead."""
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, WAITED)

    def preexec() -> None:
        # A forwarded signal that arrived since fork would run this process's Python handler here and fail the
        # Popen. exec resets caught signals anyway; ignored ones stay ignored.
        for signum in FORWARDED:
            if callable(signal.getsignal(signum)):
                signal.signal(signum, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        setup()

    try:
        child = subprocess.Popen(argv, preexec_fn=preexec, **popen)
    except BaseException:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        raise
    if wait:
        thread = threading.Thread(target=forward_with_senders, args=(child, received, on_signal, wait), daemon=True)
        try:
            thread.start()
        except RuntimeError as exc:
            try:
                print(f"gate: {exc}; forwarding signals without naming their senders.", file=sys.stderr)
            except Exception:
                pass
        else:
            thread.join()
        if child.returncode is not None:
            return child.returncode
    for signum in FORWARDED:
        signal.signal(signum, lambda number, _frame: forward(child, number))
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    return child.wait()


def forward_with_senders(child: subprocess.Popen, received: list[dict], on_signal, wait) -> None:
    while child.poll() is None:
        info = wait(WAITED, 0.2)
        if info and info.si_signo in FORWARDED:
            try:
                entry = sender(info)
            except Exception as exc:
                entry = {"signal": signal.Signals(info.si_signo).name, "sender_error": error_of(exc)}
            error = forward(child, info.si_signo)
            try:
                received.append({**entry, "forward_error": error} if error else entry)
                on_signal()
            except Exception:
                pass


def forward(child: subprocess.Popen, signum: int) -> dict | None:
    """Send signum on to the child. A failure (a child of another uid, such as sudo) is reported and returned
    (see error_of), never raised, so later signals are still forwarded."""
    try:
        child.send_signal(signum)
        return None
    except Exception as exc:
        error = error_of(exc)
    try:
        errno = f" (errno {error['errno']})" if error["errno"] is not None else ""
        print(f"gate: could not pass {signal.Signals(signum).name} on to pid {child.pid}: {error['type']}{errno}",
              file=sys.stderr)
    except Exception:
        pass
    return error


def sender(info) -> dict:
    """Who sent a signal. Its comm is settable by the process itself, so it is kept only if in PROGRAMS, else
    "other"."""
    try:
        comm = (PROC / str(info.si_pid) / "comm").read_bytes().decode(errors="replace").strip()
    except OSError:
        comm = None
    else:
        comm = comm if comm in PROGRAMS else "other"
    return {"signal": signal.Signals(info.si_signo).name, "pid": info.si_pid, "uid": info.si_uid,
            "si_code": info.si_code, "comm": comm}


def shell_code(code: int) -> int:
    """A child killed by signal N reports 128+N, as a shell does."""
    return 128 - code if code < 0 else code


TERMINAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,63}")  # an HC terminal id


def terminal_id(value: object) -> str:
    """An HC terminal id as stored, shown and passed on: "" for none, "?" for one not shaped like TERMINAL."""
    if not value:
        return ""
    return value if isinstance(value, str) and TERMINAL.fullmatch(value) else "?"


def description(kind: str) -> str:
    """systemd's description of a run's scope or a job's unit, which the user manager logs to the journal and
    syslog: `gate run <terminal>`, the terminal only if shaped like an HC terminal id. The name is free text."""
    terminal = os.environ.get("HC_TERMINAL_ID", "")
    return f"gate {kind} {terminal}" if TERMINAL.fullmatch(terminal) else f"gate {kind}"


def scope_prefix(pool: str, limit: int | None, extras: list[str] = (), description: str = "gate run") -> list[str]:
    """systemd-run arguments for a run's scope: jobs in gate-background.slice, the rest in gate.slice.
    `extras` are further properties of a limited scope (OOMPolicy, MemorySwapMax). The description is set because
    systemd's default is the command line, which the user manager logs to the journal and syslog."""
    scope = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--description={description}",
             f"--slice={'gate-background.slice' if pool == 'job' else 'gate.slice'}"]
    if limit:
        scope += ["-p", f"MemoryMax={limit}", "-p", f"MemoryHigh={limit * 7 // 8}"]
        scope += [arg for extra in extras for arg in ("-p", extra)]
    return scope


def extra_sets(extras: list[str]) -> list[list[str]]:
    """All extras, then each one left out, then none: what to try when systemd refuses a property."""
    sets = [extras, *([extra for extra in extras if extra != left_out] for left_out in extras), []]
    return [list(kept) for kept in dict.fromkeys(tuple(kept) for kept in sets)]


def working_scope(pool: str, limit: int | None, swap: int | None,
                  description: str) -> tuple[list[str] | None, int | None]:
    """The first scope systemd accepts, dropping refused extras before the limit, and the limit it carries."""
    # systemd before 253 has no OOMPolicy for scopes; the kernel still enforces MemoryMax without it.
    extras = ["OOMPolicy=stop", *([f"MemorySwapMax={swap}"] if swap is not None else [])]
    tries = [*((limit, kept) for kept in extra_sets(extras)), (None, [])] if limit else [(None, [])]
    for applied, kept in tries:
        scope = scope_prefix(pool, applied, kept, description)
        if scope_works(scope):
            return scope, applied
    return None, None


def scope_works(scope: list[str]) -> bool:
    """A probe that fails, cannot start or takes over 10 s counts as refused, so the fallback chain goes on."""
    try:
        probe = subprocess.run([*scope, "true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def low_priority(argv: list[str], pool: str, limit: int | None, sidecar: Path,
                 swap: int | None = None, description: str = "gate run") -> tuple[list[str], int | None]:
    """On Linux, run argv in a transient scope (low CPU weight, optional memory limit) when the user manager
    allows it, under the gate's `inscope` wrapper, which records the scope's memory numbers in `sidecar`.
    Returns the argv to start and the memory limit actually applied."""
    if not LINUX:
        return argv, None
    launcher = shutil.which("systemd-run") and (SLICE_DIR / "gate.slice").is_file()
    scope, applied = working_scope(pool, limit, swap, description) if launcher else (None, None)
    if limit and not applied:
        print(f"gate: could not apply the {fmt_size(limit)} memory limit on {HOST}; running without it.", file=sys.stderr)
    if scope is None:
        return argv, None
    wrapper = [sys.executable, str(Path(__file__).resolve()), "inscope", str(sidecar), "--"]
    return [*scope, "--", *wrapper, *argv], applied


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


# ---------------------------------------------------------------- memory limits and peaks

CGROUP_ROOT = Path("/sys/fs/cgroup")
OOM_SCORE_ADJ = Path("/proc/self/oom_score_adj")
PROC_SELF_CGROUP = Path("/proc/self/cgroup")
MEM_LOG_MAX = 4 * 2**20


def run_limit(cfg: dict, pool: str, requested: int | None) -> int | None:
    """MemoryMax for this run's scope: --mem, else the pool's entry in "mem". None while mem_enforce is off."""
    if not LINUX or not cfg.get("mem_enforce"):
        return None
    return requested or cfg["mem"].get(pool)


def own_cgroup() -> Path | None:
    """This process's cgroup v2 directory (the 0:: line), whether or not it has the memory controller."""
    try:
        lines = PROC_SELF_CGROUP.read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            path = CGROUP_ROOT / line[3:].strip().lstrip("/")
            return path if path.is_dir() else None
    return None


def cgroup_value(cgroup: Path, name: str) -> int | None:
    try:
        return int((cgroup / name).read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def oom_kills(cgroup: Path) -> int | None:
    """The scope's OOM kill count; None without the memory controller or with an unreadable memory.events."""
    try:
        lines = (cgroup / "memory.events").read_text().splitlines()
        return int(dict(line.split(None, 1) for line in lines if " " in line).get("oom_kill", 0))
    except (OSError, ValueError):
        return None


def gate_scope(cgroup: object) -> bool:
    """Whether a cgroup is a transient run-*.scope in a gate slice, the only cgroup that holds just one run.
    A wrapper started outside one (by a stand-in systemd-run) sits in its caller's cgroup, among processes
    that are not the run's."""
    if not isinstance(cgroup, (str, Path)):
        return False
    path = Path(cgroup)
    return path.parent.name in SLICES and path.name.startswith("run-") and path.name.endswith(".scope")


SCOPE_DIRS_MAX = 64


def scope_processes(cgroup: object) -> list[int] | None:
    """The pids in a run's gate scope and in the cgroups below it, since cgroup.procs is not recursive (at most
    SCOPE_DIRS_MAX directories are read). Any other cgroup, a scope that is gone and a garbled file give none.
    None when a cgroup.procs could not be read for another reason, which may pass."""
    if not gate_scope(cgroup):
        return []
    pids, dirs = [], collections.deque([Path(cgroup)])
    seen = 0
    try:
        while dirs and seen < SCOPE_DIRS_MAX:
            directory = dirs.popleft()
            seen += 1
            try:
                pids += [int(pid) for pid in (directory / "cgroup.procs").read_text().split()]
                with os.scandir(directory) as entries:
                    dirs.extend(Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False))
            except (FileNotFoundError, NotADirectoryError):
                if seen == 1:
                    return []
    except ValueError:
        return []
    except OSError:
        return None
    return pids


def left_running(cgroup: object) -> dict | None:
    """The processes in this run's scope at the moment its command exited (they outlive it there; some may be
    exiting themselves): how many, the first five pids and summaries of the command lines of those that have one
    (see proc_argv and summarize). None when there are none or the scope cannot be read. They are only named,
    never waited for or signalled."""
    pids = [pid for pid in scope_processes(cgroup) or () if pid != os.getpid()]
    if not pids:
        return None
    commands = [summarize(argv, "") for argv in map(proc_argv, pids[:5]) if argv]
    return {"count": len(pids), "pids": pids[:5], "commands": commands[:3]}


def write_sidecar(path: Path, data: dict) -> None:
    """Memory telemetry is best effort: an unwritable state directory must not stop the command."""
    try:
        write_json(path, data)
    except OSError:
        pass


FORWARDED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
WAITED = (*FORWARDED, signal.SIGCHLD)  # SIGCHLD wakes the forwarding thread as soon as the child exits


def raise_oom_score() -> None:
    """In the command's process before exec, on Linux: raise its oom_score_adj by 100 (allowed unprivileged),
    so the kernel kills it before the ~10 MB wrapper."""
    if not LINUX:
        return
    try:
        OOM_SCORE_ADJ.write_text(str(min(1000, int(OOM_SCORE_ADJ.read_text()) + 100)))
    except (OSError, ValueError):
        pass


def inscope(args: argparse.Namespace) -> int:
    """Run the command inside its scope, then write the scope's memory peak and OOM kills to the sidecar.
    It outlives the command, so the numbers are read before systemd removes the scope, also when a memory
    limit stops the scope (that sends SIGTERM, which is forwarded, not fatal, here). The sidecar names each
    signal's sender as it arrives, so they survive a wrapper killed later; a sidecar without "peak_bytes"
    means the wrapper never finished."""
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    sidecar = Path(args.sidecar)
    cgroup = own_cgroup()
    found: dict = {"cgroup": str(cgroup) if cgroup else None}
    received: list[dict] = []

    def save(**numbers) -> None:
        found.update(numbers)
        write_sidecar(sidecar, {**found, **({"signal_from": received} if received else {})})

    save()
    try:
        code = shell_code(run_forwarded(command, received, save, raise_oom_score))
    except OSError as exc:
        code = not_started(exc)
    try:
        left = left_running(cgroup) if cgroup else None
    except Exception:
        left = None
    # memory.peak needs Linux 5.19; on older kernels no peak is recorded.
    save(peak_bytes=cgroup_value(cgroup, "memory.peak") if cgroup else None,
         oom_kill=oom_kills(cgroup) if cgroup else None, **({"scope_left_running": left} if left else {}))
    return code


def lease_memory(lease: dict) -> int | None:
    """memory.current of the scope a lease's command runs in, when the gate's wrapper reported one."""
    if not LINUX:
        return None
    try:
        found = json.loads((STATE / "scopes" / f"{lease['pid']}.json").read_text())
    except (OSError, ValueError, RecursionError):  # JSON nested past the parser's depth raises RecursionError
        return None
    cgroup = found.get("cgroup") if isinstance(found, dict) else None
    return cgroup_value(Path(cgroup), "memory.current") if isinstance(cgroup, str) and cgroup else None


def finish_run(record: dict, sidecar: Path, code: int, started: float, limit: int | None,
               signal_from: list[dict] = (), caller_gone: bool = False) -> int:
    """Log one record for a run that used the scope wrapper, also when the wrapper died before writing its
    numbers, and say when a process in the scope was killed for memory or was left running. Returns the run's
    own exit code, whatever fails after it is known."""
    try:
        result = json.loads(sidecar.read_text())
    except (OSError, ValueError, RecursionError):  # JSON nested past the parser's depth raises RecursionError
        result = None
    try:
        sidecar.unlink(missing_ok=True)
    except OSError:
        pass
    if not isinstance(result, dict):
        result, lost = {}, "never_started"
    else:
        lost = None if "peak_bytes" in result else "killed"
    if lost == "killed":
        # The wrapper died without looking at its scope, and the command may still run there.
        try:
            left = left_running(result.get("cgroup"))
        except Exception:
            left = None
        if left:
            result["scope_left_running"] = left
    try:
        entry = {**run_record(record, result, signal_from), "duration_s": round(time.time() - started, 1),
                 "exit": code, "limit_bytes": limit, **({"wrapper_lost": lost} if lost else {}),
                 **({"caller_gone": True} if caller_gone else {})}
        log_peak(entry)
    except Exception:
        return code
    if entry["oom_kill"]:
        peak = entry["peak_bytes"]
        numbers = [*([f"peak {fmt_size(peak)}"] if peak is not None else []),
                   *([f"limit {fmt_size(limit)}"] if limit else [])]
        detail = f" ({', '.join(numbers)})" if numbers else ""
        try:
            print(f"gate: a process in {record['summary']} was killed for memory{detail}.", file=sys.stderr)
        except Exception:
            pass
    left = entry.get("scope_left_running")
    try:
        if left:
            note_leftover(record, result.get("cgroup"))
            more = left["count"] - len(left["pids"])
            pids = ", ".join(map(str, left["pids"])) + (f" and {more} more" if more > 0 else "")
            moment = "its wrapper was killed" if lost else "the command exited"
            print(f"gate: {left['count']} process(es) from this run were still running in its scope at the moment "
                  f"{moment} (some may have been exiting): {pids}; they are not stopped.", file=sys.stderr)
    except Exception:
        pass
    return code


SIGNAL_NAMES = frozenset(member.name for member in signal.Signals)
ERROR_NAMES = frozenset(name for name, value in vars(builtins).items()
                        if isinstance(value, type) and issubclass(value, BaseException))


def stored_error(value: object) -> dict | None:
    """An error as stored: a builtin exception's type name (else "other") and its errno, never its message."""
    if not isinstance(value, dict):
        return None
    name, errno = value.get("type"), value.get("errno")
    return {"type": name if isinstance(name, str) and name in ERROR_NAMES else "other",
            "errno": errno if type(errno) is int else None}


def error_of(exc: BaseException) -> dict:
    return stored_error({"type": type(exc).__name__, "errno": getattr(exc, "errno", None)})


def stored_sender(sent: object, layer: str) -> dict | None:
    """A signal sender as stored, rebuilt from fixed keys: a known signal name (else "?"), int ids, a comm in
    PROGRAMS (else "other") and errors per stored_error. Any other key is dropped."""
    if not isinstance(sent, dict):
        return None
    name, comm = sent.get("signal"), sent.get("comm")
    entry = {"layer": layer, "signal": name if isinstance(name, str) and name in SIGNAL_NAMES else "?"}
    entry.update({key: sent[key] if type(sent[key]) is int else None
                  for key in ("pid", "uid", "si_code") if key in sent})
    if "comm" in sent:
        entry["comm"] = None if comm is None else comm if isinstance(comm, str) and comm in PROGRAMS else "other"
    entry.update({key: stored_error(sent[key]) for key in ("sender_error", "forward_error") if key in sent})
    return entry


def stored_leftovers(left: object, cgroup: object) -> dict | None:
    """A scope's leftovers as stored: a positive count, int pids and summaries that pass listed (else "other");
    None for any other shape or a cgroup that is not a gate scope."""
    if not (isinstance(left, dict) and type(left.get("count")) is int and left["count"] > 0
            and isinstance(left.get("pids"), list) and gate_scope(cgroup)):
        return None
    commands = left.get("commands") if isinstance(left.get("commands"), list) else []
    return {"count": left["count"], "pids": [pid for pid in left["pids"] if type(pid) is int][:5],
            "commands": [command if listed(command) else "other" for command in commands][:3]}


def run_record(lease: dict, result: dict, signal_from: list[dict] = ()) -> dict:
    """The record fields a run's lease, its wrapper's scope file and the gate's own senders give, rebuilt from
    fixed keys and listed words (see stored_sender and stored_leftovers). A scope-file field of the wrong shape
    counts as missing."""
    peak, oom_kill = result.get("peak_bytes"), result.get("oom_kill")
    left = stored_leftovers(result.get("scope_left_running"), result.get("cgroup"))
    from_wrapper = result.get("signal_from")
    senders = [entry for entry in (stored_sender(sent, "gate") for sent in signal_from) if entry]
    # The wrapper also names the copy of each signal the gate forwarded to it. Drop one such copy per signal the
    # gate named; a gate forwarding with handlers names none, and then the copy is the only trace of the signal.
    unnamed = collections.Counter(sent["signal"] for sent in senders)
    for sent in from_wrapper if isinstance(from_wrapper, list) else []:
        entry = stored_sender(sent, "wrapper")
        if not entry:
            continue
        if entry.get("pid") == lease.get("pid") and unnamed[entry["signal"]]:
            unnamed[entry["signal"]] -= 1
        else:
            senders.append(entry)
    return {"ts": time.time(), "host": HOST, "pool": lease.get("pool"), "terminal": terminal_id(lease.get("terminal")),
            "cwd": lease.get("cwd"), "summary": summary_of(lease),
            "peak_bytes": peak if type(peak) is int else None, "oom_kill": oom_kill if type(oom_kill) is int else None,
            **({"signal_from": senders} if senders else {}), **({"scope_left_running": left} if left else {})}


def log_lost_gate(lease: dict) -> None:
    """Log the run of a dead gate (one killed before finish_run) from the scope file its wrapper wrote, then
    remove the file. Renaming it first claims it, so reclaimers racing on the same lease log it once.

    A wait marker never claims it: a gate removes its marker before it writes its scope file, so a marker is
    no run. A gate killed after admission can leave both its lease and its marker; were the marker allowed to
    claim, the run's pool would be whichever reclaimer renamed first (wait:heavy instead of heavy)."""
    if str(lease.get("pool")).startswith("wait:"):
        return
    scope = STATE / "scopes" / f"{lease['pid']}.json"
    claimed = scope.with_name(f".{scope.name}.lost-{os.getpid()}")
    try:
        scope.rename(claimed)
    except OSError:
        return
    try:
        result = json.loads(claimed.read_text())
        if isinstance(result, dict):
            log_peak({**run_record(lease, result), "duration_s": None, "exit": None, "limit_bytes": None,
                      "gate_lost": True})
            if scope_processes(result.get("cgroup")):
                note_leftover(lease, result.get("cgroup"))
    except Exception:  # every admission reclaims leases, so a scope file of any shape must not stop it
        pass
    try:
        claimed.unlink()
    except OSError:
        pass


def note_leftover(lease: dict, cgroup: object) -> None:
    """Note a scope that still runs after its gate run ended, for `gate status` to show until it empties."""
    if not isinstance(cgroup, str):
        return
    try:
        write_json(STATE / "leftovers" / f"{Path(cgroup).name}.json",
                   {"cgroup": cgroup, "terminal": terminal_id(lease.get("terminal")), "name": lease.get("name"),
                    "summary": summary_of(lease), "started": lease.get("started"),
                    "ended": time.time()})
    except OSError:
        pass


def leftover_scopes() -> list[dict]:
    """The noted scopes that still have processes, with their count (None while the scope cannot be read). A note
    that cannot be parsed, or whose scope is empty, gone or not a gate scope, is removed; concurrent callers may
    remove the same one."""
    found = []
    for path in sorted((STATE / "leftovers").glob("*.json")):
        try:
            note = json.loads(path.read_text())
        except (OSError, ValueError):
            note = None
        pids = scope_processes(note.get("cgroup")) if isinstance(note, dict) else []
        if pids is None or pids:
            kept = {key: value for key, value in note.items() if key != "command"}
            found.append({**kept, "terminal": terminal_id(note.get("terminal")), "summary": summary_of(note),
                          "processes": len(pids) if pids else None})
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return found


def leftover_lines(left: list[dict]) -> list[str]:
    now = time.time()
    lines = []
    for note in left:
        ended, count = note.get("ended"), note["processes"]
        since = age(now - ended) if type(ended) in (int, float) else "?"
        lines.append(f"  {str(note.get('terminal') or '?'):<6} {str(note.get('name'))[:28]:<28} {since:>6} "
                     f"{'?' if count is None else count} process{'' if count == 1 else 'es'}  "
                     f"{note['summary'][:70]}")
    return lines


def log_peak(entry: dict) -> None:
    """Append one JSON line to memory.jsonl; past MEM_LOG_MAX bytes the older half is dropped."""
    path = STATE / "memory.jsonl"
    private_dir(path.parent)
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600), "a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            if os.fstat(stream.fileno()).st_mode & 0o077:
                os.fchmod(stream.fileno(), 0o600)  # one created by an older gate; it names commands and paths
        except OSError:
            pass
        stream.write(json.dumps(entry) + "\n")
        stream.flush()
        if stream.tell() > MEM_LOG_MAX:
            stream.seek(0)
            lines = stream.readlines()
            stream.seek(0)
            stream.truncate()
            stream.writelines(lines[len(lines) // 2:])


def percentile(ordered: list[int], share: float) -> int:
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def mem_report(args: argparse.Namespace) -> int:
    groups: dict[tuple[str, str], list[dict]] = {}
    try:
        lines = (STATE / "memory.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("peak_bytes"), int):
            groups.setdefault((entry.get("cwd", ""), summary_of(entry)), []).append(entry)
    if not groups:
        print(f"No memory peaks logged on {HOST} yet. Gated runs record one each on Linux, in {STATE}/memory.jsonl.")
        return 0
    rows = []
    for (cwd, command), entries in groups.items():
        peaks = sorted(entry["peak_bytes"] for entry in entries)
        killed = sum(1 for entry in entries if entry.get("oom_kill"))
        rows.append((percentile(peaks, 0.95), percentile(peaks, 0.5), peaks[-1], len(peaks), killed, cwd, command))
    print(f"Memory peaks of gated runs on {HOST} (runs, p50, p95, max, directory, command summary):")
    for p95, p50, top, count, killed, cwd, command in sorted(rows, reverse=True)[:args.top]:
        note = f"  [{killed} OOM-killed]" if killed else ""
        where = cwd.replace(str(HOME), "~", 1) if cwd.startswith(str(HOME)) else cwd
        print(f"  {count:>5} {fmt_size(p50):>6} {fmt_size(p95):>6} {fmt_size(top):>6}  {where}  {command[:70]}{note}")
    return 0


TURNED_OFF = -2  # wait_for's answer when `gate off` released the waiter: run the command directly


def wait_for(pool: str, record: dict, cfg: dict, reasons: list[str], max_wait: float | None) -> int | None:
    marker = STATE / f"wait-{os.getpid()}.json"
    write_json(marker, {**record, "pool": f"wait:{pool}", "reasons": reasons})
    print(f"gate: waiting on {HOST} because {'; '.join(reasons)}. `gate status` shows the queue.", file=sys.stderr)
    deadline = time.time() + max_wait if max_wait else None
    last_note = time.time()
    loaded = installed_version()
    try:
        while deadline is None or time.time() < deadline:
            time.sleep(5)
            if loaded and installed_version() != loaded:
                # A gate update while queued: continue on the installed code, as the same waiter.
                print("gate: the gate was updated while waiting; continuing on the new version.", file=sys.stderr)
                os.environ["GATE_WAIT_SINCE"] = repr(record["started"])
                touch(record.get("command_file"))  # the exec drops its flock; this keeps a sweep off it meanwhile
                os.execv(sys.executable, [sys.executable, str(INSTALLED), *sys.argv[1:]])
            if OFF.exists():
                print("gate: the gate was turned off; running now.", file=sys.stderr)
                return TURNED_OFF
            marker.touch()  # heartbeat: a stopped waiter stops touching and loses its place (queue_reasons)
            fd, reasons = admit(pool, record, cfg)
            if fd is not None:
                print(f"gate: admitted after {age(time.time() - record['started'])}.", file=sys.stderr)
                return fd
            write_json(marker, {**record, "pool": f"wait:{pool}", "reasons": reasons})  # why, for queue_reasons
            if time.time() - last_note >= 60:
                print(f"gate: still waiting: {'; '.join(reasons)}", file=sys.stderr)
                last_note = time.time()
        print(refusal(pool, reasons, "", cfg, WAIT_LONGER), file=sys.stderr)
        return None
    finally:
        marker.unlink(missing_ok=True)


def touch(path: str | None) -> None:
    try:
        if path:
            os.utime(path)
    except OSError:
        pass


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


def check_spawn(args: argparse.Namespace) -> int:
    if args.on:
        return subprocess.run(["hc", "exec", "--on", args.on, REMOTE_CHECK]).returncode
    if OFF.exists():
        return 0
    cfg = settings()
    reasons = overloads(snapshot(), cfg, "spawn")
    if reasons:
        print(refusal("spawn", reasons, "", cfg))
        return REFUSED
    return 0


def job(args: argparse.Namespace) -> int:
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not JOB_NAME.fullmatch(args.name) or not command:
        sys.exit("gate job: give a short name (letters, digits, . _ -) and a command")
    if held_by_ancestor():
        argv = command_argv(command)
        try:
            os.execvp(argv[0], argv)
        except OSError as error:
            return not_started(error)
    cfg = settings()
    impossible = None if OFF.exists() else never_fits(cfg, "job", args.mem)
    if impossible:
        print(impossible, file=sys.stderr)
        return REFUSED
    mem = ["--mem", str(args.mem)] if args.mem else []
    # The command goes to the inner run in a private file, not in its argv, which systemd stores as the unit's
    # ExecStart and journald attaches (_CMDLINE) to every line the job prints. The inner run deletes it when done.
    private_dir(STATE / "jobs")
    sweep_command_files()
    fd, command_file = tempfile.mkstemp(prefix=f"{args.name}.", suffix=".cmd", dir=STATE / "jobs")
    with os.fdopen(fd, "w") as stream:
        json.dump(command, stream)
    inner = [sys.executable, str(Path(__file__).resolve()), "run", "--wait", "--pool", "job", "--name", args.name, *mem,
             "--command-file", command_file]
    try:
        return start_job(args, cfg, inner)
    except BaseException:
        Path(command_file).unlink(missing_ok=True)
        raise


def start_job(args: argparse.Namespace, cfg: dict, inner: list[str]) -> int:
    if LINUX and shutil.which("systemd-run"):
        unit = f"gate-job-{args.name}"
        who = terminal_id(os.environ.get("HC_TERMINAL_ID"))
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--same-dir", f"--unit={unit}",
                        f"--description={description('job')}",
                        "--slice=gate-background.slice", "-p", "Nice=10", f"--setenv=HC_TERMINAL_ID={who}",
                        "--", *inner], check=True)
        # Requested only: the inner run confirms "memory limit ... applied" in the journal, or warns.
        limit = run_limit(cfg, "job", args.mem)
        cap = f", memory limit {fmt_size(limit)} requested" if limit else ""
        print(f"Started {unit} in gate-background.slice (low CPU weight{cap}). "
              "It waits for the background slot and enough free memory.\n"
              f"Follow:  journalctl --user -u {unit} -f\nStop:    systemctl --user stop {unit}")
        return 0
    log = STATE / "jobs" / f"{args.name}.log"
    private_dir(log.parent)
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "ab") as stream:
        os.fchmod(stream.fileno(), 0o600)  # one created by an older gate
        process = subprocess.Popen(["nice", "-n", "10", *inner], stdout=stream, stderr=stream,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
    print(f"Started job {args.name} (pid {process.pid}) at low priority. It waits for the background slot.\n"
          f"Follow:  tail -f {log}\nStop:    kill {process.pid}")
    return 0


def status(args: argparse.Namespace) -> int:
    cfg = settings()
    snap = snapshot()
    held = leases()
    left = leftover_scopes()
    if args.json:
        now = time.time()
        held = [{**lease, "age_s": round(now - lease["started"]), "long": is_long(lease, cfg),
                 "mem_bytes": lease_memory(lease)} for lease in held]
        print(json.dumps({**snap, "off": OFF.exists(), "limits": cfg, "leases": held, "leftovers": left,
                          "overloaded": overloads(snap, cfg, "heavy")}, indent=2))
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
    if left:
        print("Still running after their gate run ended (terminal, name, time since, processes, command; "
              "not counted against slots):")
        print("\n".join(leftover_lines(left)))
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

Memory (Linux only; macOS ignores all of it), in `~/.config/resource-gate/config.json`:

- `"mem_enforce": false` (the default) applies no memory limit anywhere. Set it back to false to stop the `gate job` limit (`mem.job`, default 8G, OOMPolicy=stop, MemorySwapMax `mem.swap_max` 1G) and `--mem` limits; runs already started keep theirs.
- `"mem": {"admit_gb": {"heavy": 0, "job": 0}}` turns off the free-memory reserve checked before admitting a run (the smaller of 4 / 8 GB and 12.5% / 25% of RAM).
- `~/.local/state/resource-gate/memory.jsonl` holds one line per finished gated run (peak memory and a summary of the command: its program and verb only if they are in the gate's fixed word lists, else `other`, and a count of the other arguments, never their values; read by `gate mem-report`; mode 0600); it is trimmed at 4 MB and safe to delete. `scopes/` beside it holds per-run scratch files.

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


def edit_hooks(path: Path, add: bool) -> bool:
    path = path.resolve()
    data = json.loads(path.read_text()) if path.is_file() else {}
    data["hooks"] = data.get("hooks") or {}
    entries = data["hooks"].get("PreToolUse") or []
    kept = [e for e in entries if not any("resource-gate" in h.get("command", "") for h in e.get("hooks", []))]
    if add:
        kept.append({"matcher": "Bash", "hooks": [{"type": "command", "command": hook_command(), "timeout": 30}]})
    if kept == entries:
        return False
    data["hooks"]["PreToolUse"] = kept
    if not kept:
        del data["hooks"]["PreToolUse"]
    if path.is_file() and not path.with_name(path.name + BACKUP).exists():
        shutil.copy2(path, path.with_name(path.name + BACKUP))
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        stream.write(json.dumps(data, indent=2) + "\n")
    os.chmod(staged, mode)
    os.replace(staged, path)
    return True


def install_file(source: Path, target: Path) -> None:
    """Copy beside the target, then rename over it, so a running or waiting gate never reads a half-written file."""
    fd, staged = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    os.close(fd)
    try:
        shutil.copy2(source, staged)
        os.chmod(staged, 0o755)
        os.replace(staged, target)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise


def install(args: argparse.Namespace) -> int:
    INSTALLED.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    if source != INSTALLED.resolve():
        install_file(source, INSTALLED)
    LINK.parent.mkdir(parents=True, exist_ok=True)
    wrapper = f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(INSTALLED))} "$@"\n'
    if not LINK.is_file() or LINK.read_text() != wrapper:
        LINK.write_text(wrapper)
        LINK.chmod(0o755)
    HOOK.write_text(hook_script(f"{shlex.quote(sys.executable)} {shlex.quote(str(INSTALLED))} hook"))
    HOOK.chmod(0o755)
    UNDO.write_text(UNDO_TEXT)
    private_dir(STATE)
    for path in (STATE, *STATE.iterdir()):  # older gates created these 0755
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
    slices = install_slices()
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if d.is_dir() and edit_hooks(d / "settings.json", True)]
    changed += [str(d / "hooks.json") for d in codex if d.is_dir() and edit_hooks(d / "hooks.json", True)]
    print(json.dumps({"installed": str(INSTALLED), "command": str(LINK), "changed": changed, "slices": slices, "undo": str(UNDO)}))
    return 0


def uninstall(args: argparse.Namespace) -> int:
    claude, codex = config_dirs()
    changed = [str(d / "settings.json") for d in claude if (d / "settings.json").is_file() and edit_hooks(d / "settings.json", False)]
    changed += [str(d / "hooks.json") for d in codex if (d / "hooks.json").is_file() and edit_hooks(d / "hooks.json", False)]
    LINK.unlink(missing_ok=True)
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
    p.add_argument("--mem", type=mem_request, help="memory to reserve before starting; also a hard limit when mem_enforce is on")
    p.add_argument("--command-file", help=argparse.SUPPRESS)  # internal: how gate job passes its command
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=run)
    p = sub.add_parser("job")
    p.add_argument("--mem", type=mem_request, help="memory to reserve before starting; also a hard limit when mem_enforce is on")
    p.add_argument("name")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=job)
    p = sub.add_parser("check")
    p.add_argument("what", choices=["spawn"])
    p.add_argument("--on")
    p.set_defaults(func=check_spawn)
    p = sub.add_parser("wait")
    p.add_argument("what", choices=["spawn"])
    p.set_defaults(func=wait_spawn)
    p = sub.add_parser("status")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=status)
    p = sub.add_parser("mem-report")
    p.add_argument("--top", type=int, default=30)
    p.set_defaults(func=mem_report)
    p = sub.add_parser("inscope")  # internal: runs inside a gated scope, see low_priority
    p.add_argument("sidecar")
    p.add_argument("command", nargs=argparse.REMAINDER)
    p.set_defaults(func=inscope)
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

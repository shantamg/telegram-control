#!/usr/bin/env python3
"""Notice a process group that is eating this host's memory or disk and say who started it. A memory runaway
is stopped before the host runs out (only when enforcement is switched on); disk pressure is only reported.

runaway-watch run [--config PATH]       the daemon (systemd: deploy/runaway-watch@.service)
runaway-watch once [--config PATH]      one scan: print host signals and the unit table, act on nothing
runaway-watch check-config [PATH]       validate a config file and print the settings that would apply

Report-only by default: with `enforce_signals` and `enforce_hold` off it logs and messages what it WOULD
do. Thresholds, stages and the reasoning behind them are in docs/runaway-watch.md.
Inputs are /proc, /sys/fs/cgroup, the gate's state directory and this program's own config only; text read
from agents or leases is shown (redacted), never acted on. Log files are named, never read.
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import gc
import json
import math
import os
import queue
import re
import shutil
import signal
import socket
import stat as statmod
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

LINUX = sys.platform.startswith("linux")
HOST = socket.gethostname().split(".")[0]
GB = 1024 ** 3
HOME = Path.home()
XDG_STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
DEFAULT_CONFIG = Path("/etc/runaway-watch/config.json")
HOLD_NAME = "hold.flag"  # not *.json: the gate globs *.json for leases
TERMINAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,63}")
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}")
GATE_SCOPE = re.compile(r"/gate(?:-background)?\.slice/[^/]+\.(?:scope|service)$")
SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
INTERPRETERS = re.compile(r"(python\d?(\.\d+)?|node|bun|deno|ruby|perl)$")
NOTICE, WARN, STOP = 1, 2, 3
STAGE = {NOTICE: "NOTICE", WARN: "WARN", STOP: "STOP"}
INF = float("inf")
CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
CONFIG_MAX_BYTES = 64 * 1024
LEASE_MAX_BYTES = 16 * 1024
HOLD_MAX_BYTES = 4 * 1024
MAX_HOLD_S = 3600  # the gate ignores a longer hold

# ---------------------------------------------------------------- config

# name: (default, type, low, high). Lists hold strings (or ints for ports); bounds apply to their length.
SCHEMA: dict[str, tuple] = {
    "enforce_signals": (False, bool, None, None),   # SIGTERM, then SIGKILL, to a memory runaway for real
    "enforce_hold": (False, bool, None, None),      # write the gate hold flag for real
    "coordinator": ("", str, 0, 64),                # hc terminal for escalations; "" = log only
    "hc_command": ("hc", str, 1, 200),
    "light_tick_s": (5, float, 1, 60),
    "full_tick_s": (30, float, 5, 600),
    "leak_window_min": (60, float, 10, 360),
    "leak_slope_gb_h": (0.5, float, 0.05, 50),
    "leak_r2": (0.9, float, 0.5, 1),
    "leak_size_pct": (10, float, 1, 90),
    "sustained_window_min": (10, float, 2, 120),
    "sustained_slope_gb_h": (1.0, float, 0.1, 100),
    "sustained_r2": (0.8, float, 0.5, 1),
    "fast_window_min": (5, float, 1, 30),
    "fast_slope_gb_min": (0.5, float, 0.05, 50),
    "fast_r2": (0.8, float, 0.5, 1),
    "startup_grace_min": (5, float, 0, 120),        # a new unit's first minutes are startup, not growth
    "runaway_size_pct": (15, float, 1, 90),
    "runaway_projection_min": (60, float, 5, 600),
    "notice_projection_min": (120, float, 10, 1440),
    "warn_projection_min": (30, float, 2, 600),
    "warn_psi_full_avg60": (10, float, 1, 100),
    "stop_headroom_pct": (5, float, 1, 50),
    "stop_psi_full_avg10": (30, float, 5, 100),
    "stop_psi_sustain_s": (20, float, 0, 600),
    "thrash_skip_psi_full_avg10": (20, float, 5, 100),
    "max_cached_table_s": (300, float, 30, 3600),
    "disk_path": ("/", str, 1, 200),
    "stop_disk_free_gb": (3, float, 0.5, 1000),     # below this: a STOP-level disk report and the gate hold
    "disk_writer_min_mb_s": (2, float, 0.1, 10000),
    "term_grace_s": (10, float, 1, 120),
    "min_stop_interval_s": (60, float, 10, 3600),
    "hold_ttl_s": (600, float, 60, 3600),
    "hold_clear_after_s": (120, float, 10, 3600),
    "owner_idle_min": (10, float, 1, 1440),
    "message_repeat_min": (30, float, 1, 1440),
    "protected": ([], list, 0, 100),
    "agent_names": (["claude", "codex"], list, 1, 20),
    "du_dirs": ([], list, 0, 20),
    "du_interval_min": (10, float, 1, 1440),
}
DEFAULTS = {key: spec[0] for key, spec in SCHEMA.items()}
# Never stopped, whatever the config says. Matched against the command name and argv[0]/argv[1] basenames.
BUILTIN_PROTECTED = ["sshd", "sshd-session", "sshd:*", "tailscaled", "systemd", "systemd-*", "(sd-pam)", "journald",
                     "postgres", "postmaster", "postgres:*", "hc", "herdr", "herdr-*", "tmux", "tmux:*", "claude",
                     "codex", "gate", "resource-gate.py", "runaway-watch", "runaway-watch.py", "init", "dbus-daemon"]
# A process tree is cut into units below these (and below agents, other users and pid 1).
MANAGERS = ["systemd", "systemd-*", "(sd-pam)", "init", "tmux", "tmux:*", "herdr", "herdr-*", "hc", "sshd",
            "sshd-session", "sshd:*"]


def validate(raw: object) -> list[str]:
    if not isinstance(raw, dict):
        return ["config must be a JSON object"]
    problems = []
    for key, value in raw.items():
        if key not in SCHEMA:
            problems.append(f"unknown key {key!r}")
            continue
        _, kind, low, high = SCHEMA[key]
        if kind is bool:
            if not isinstance(value, bool):
                problems.append(f"{key} must be true or false")
        elif kind in (int, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind is int and not isinstance(value, int)):
                problems.append(f"{key} must be a number")
            elif not (low <= value <= high) or not math.isfinite(value):
                problems.append(f"{key}={value} is outside {low}..{high}")
        elif kind is str:
            if not isinstance(value, str) or not (low <= len(value) <= high) or "\0" in value:
                problems.append(f"{key} must be a string of {low}..{high} characters")
        elif kind is list:
            if not isinstance(value, list) or not (low <= len(value) <= high) or not all(
                    isinstance(v, str) for v in value):
                problems.append(f"{key} must be a list of {low}..{high} strings")
            elif not all(0 < len(v) <= 200 for v in value):
                problems.append(f"{key} entries must be 1..200 characters")
    merged = {**DEFAULTS, **raw} if not problems else DEFAULTS
    if not problems:
        if merged["coordinator"] and not TERMINAL.fullmatch(merged["coordinator"]):
            problems.append("coordinator must be an hc terminal name (letters, digits, _ . : @ / -)")
        if merged["light_tick_s"] > merged["full_tick_s"]:
            problems.append("light_tick_s must not exceed full_tick_s")
        if merged["warn_projection_min"] > merged["notice_projection_min"]:
            problems.append("warn_projection_min must not exceed notice_projection_min")
    return problems


def load_config(path: Path) -> tuple[dict, list[str]]:
    """The settings to run with and what was wrong. Any problem means built-in defaults, which are report-only.

    One descriptor, opened without following a symlink, is checked (regular file, owner, mode, size) and then
    read, so the file checked is the file parsed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except FileNotFoundError:
        return dict(DEFAULTS), []
    except OSError as exc:
        return dict(DEFAULTS), [f"cannot open {path} (symlinks are refused): {exc.strerror}"]
    problems = []
    try:
        info = os.fstat(fd)
        if not statmod.S_ISREG(info.st_mode):
            problems.append(f"{path} must be a regular file")
        if info.st_uid not in (0, os.getuid()):
            problems.append(f"{path} must be owned by root or uid {os.getuid()}, not uid {info.st_uid}")
        if info.st_mode & 0o022:
            problems.append(f"{path} must not be group- or world-writable (mode {info.st_mode & 0o777:o})")
        if not problems:
            chunks, size = [], 0
            while size <= CONFIG_MAX_BYTES:
                chunk = os.read(fd, CONFIG_MAX_BYTES + 1 - size)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            if size > CONFIG_MAX_BYTES:
                problems.append(f"{path} is larger than {CONFIG_MAX_BYTES} bytes")
            else:
                try:
                    raw = json.loads(b"".join(chunks))
                except ValueError as exc:
                    problems.append(f"cannot parse {path}: {exc}")
                else:
                    problems = validate(raw)
                    if not problems:
                        return {**DEFAULTS, **raw}, []
    except OSError as exc:
        problems.append(f"cannot read {path}: {exc.strerror}")
    finally:
        os.close(fd)
    return dict(DEFAULTS), problems


def read_state_file(path: Path, limit: int) -> bytes | None:
    """At most `limit` bytes of a regular file, opened without following a symlink or blocking (a FIFO or device
    is refused, not waited on). None for anything else: missing, oversized, odd or unreadable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    try:
        if not statmod.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return data if len(data) <= limit else None


def read_state_json(path: Path, limit: int):
    data = read_state_file(path, limit)
    if data is None:
        return None
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        return None


def epoch(value) -> float | None:
    """A JSON timestamp as a float, or None unless it is a finite number in a sane range (checked before float())."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1e11:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


# ---------------------------------------------------------------- privacy

SENSITIVE = r"[A-Za-z0-9_.-]*(?:token|secret|key|password|passwd|auth|credential|cookie|session)[A-Za-z0-9_.-]*"
VALUE = r"(\"[^\"]*\"|'[^']*'|[^\s\"',;&]+)"
REDACTIONS = [
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (re.compile(rf"(?i)(\"{SENSITIVE}\"\s*:\s*)\"[^\"]*\""), r'\1"[REDACTED]"'),
    (re.compile(rf"(?i)(--?{SENSITIVE})(=|\s+){VALUE}"), r"\1\2[REDACTED]"),
    (re.compile(rf"(?i)((?<![\w-]){SENSITIVE})(\s*[=:]\s*){VALUE}"), r"\1\2[REDACTED]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"), "[REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?:\.[A-Za-z0-9_-]*)?"), "[REDACTED]"),  # JWT
]
SENSITIVE_NAME = re.compile(r"(?i)token|secret|key|password|passwd|auth|credential|cookie|session")
PASSWORD_SHORT_OPTION = {"mysql", "mysqldump", "mysqladmin", "mariadb", "mariadb-dump"}  # -pSECRET
LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")  # candidates; _long_secret decides
HEX = re.compile(r"[0-9a-fA-F]{32,}")


def _random_looking(text: str) -> bool:
    """Hex, or base64 (digits optional) of 32+ characters; with - or _ in it, it must also mix in digits."""
    core = text.strip("=")
    if len(core) < 32:
        return False
    if HEX.fullmatch(core):
        return True
    upper, lower = any(c.isupper() for c in core), any(c.islower() for c in core)
    if "-" in core or "_" in core:
        return upper and lower and any(c.isdigit() for c in core)
    return upper and lower


def _base64_with_separators(run: str) -> bool:
    """32+ characters of base64 with '/' or '+' in it and no digits (a path starts with / or ~, or is one case)."""
    core = run.strip("=")
    return (len(run) >= 32 and ("+" in core or "/" in core) and not any(c.isdigit() for c in core)
            and any(c.isupper() for c in core) and any(c.islower() for c in core)
            and ("+" in core or not run.startswith(("/", "~"))))


def _long_secret(match: re.Match) -> str:
    run = match.group(0)
    if _base64_with_separators(run):
        return "[REDACTED]"
    if "/" not in run:
        return "[REDACTED]" if _random_looking(run) else run
    parts = run.split("/")
    if not run.startswith(("/", ".", "~")) and all(_random_looking(p) or len(p) < 32 and any(c.isdigit() for c in p)
                                                    and any(c.isupper() for c in p) for p in parts if p):
        return "[REDACTED]"
    return "/".join("[REDACTED]" if len(p) >= 32 and _random_looking(p) else p for p in parts)


def redact(text: str) -> str:
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return LONG_RUN.sub(_long_secret, text)


def redact_argv(argv) -> str:
    """Redact each argument before joining, so a value with spaces in it cannot slip past a pattern."""
    out, hide_next = [], False
    program = os.path.basename(argv[0]) if argv else ""
    for arg in argv:
        if hide_next:
            out.append("[REDACTED]")
            hide_next = False
            continue
        name, eq, _ = arg.partition("=")
        if program in PASSWORD_SHORT_OPTION and arg.startswith("-p") and len(arg) > 2 and not arg.startswith("--"):
            out.append("-p[REDACTED]")
        elif arg.startswith("-") and SENSITIVE_NAME.search(name):
            if eq:
                out.append(f"{name}=[REDACTED]")
            else:
                out.append(arg)
                hide_next = True
        elif eq and not arg.startswith("-") and SENSITIVE_NAME.search(name):
            out.append(f"{name}=[REDACTED]")
        else:
            out.append(redact(arg))
    return " ".join(out)


CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text: str) -> str:
    """No NULs or C0/C1 control characters (CSI is U+009B) in anything handed to hc send; newline and tab stay."""
    return CONTROL.sub("", text)


def terminal_from_environ(raw: bytes) -> str:
    """Keep only HC_TERMINAL_ID from an environ block; nothing else leaves this function."""
    value = ""
    for item in raw.split(b"\0"):
        if item.startswith(b"HC_TERMINAL_ID="):
            value = item[15:].decode("utf-8", "replace")
            break
    return value if TERMINAL.fullmatch(value) else ""


# ---------------------------------------------------------------- reading the host (Linux)

class P:
    """One process as seen in one scan."""
    __slots__ = ("pid", "ppid", "comm", "state", "cpu", "start", "uid", "rss", "cmdline", "cgroup", "terminal", "wbytes",
                 "inexact")  # inexact: argv boundaries are unknown (macOS ps), so only argv[0] may be shown

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields.get(name))

    def names(self) -> set[str]:
        names = {self.comm or ""}
        if self.cmdline:
            names.add(os.path.basename(self.cmdline[0]))
            names.add(self.cmdline[0].split(" ")[0])
            if len(self.cmdline) > 1 and INTERPRETERS.match(os.path.basename(self.cmdline[0])):
                names.add(os.path.basename(self.cmdline[1]))
        names.discard("")
        return names

    def command(self) -> str:
        """The command line, redacted argument by argument; just the executable when argv boundaries are unknown."""
        if not self.cmdline:
            return f"[{self.comm}]"
        return redact(os.path.basename(self.cmdline[0])) if self.inexact else redact_argv(self.cmdline)


class Host:
    __slots__ = ("total", "available", "swap_free", "headroom", "mem_full10", "mem_full60", "mem_some10",
                 "io_full10", "io_full60", "disk_free", "disk_total")

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields.get(name))


class ProcFS:
    """Reads /proc and /sys/fs/cgroup, or a fake tree under other roots (tests)."""

    platform = "linux"

    def __init__(self, proc: str | Path = "/proc", cgroup: str | Path = "/sys/fs/cgroup"):
        self.proc, self.cgroot = Path(proc), Path(cgroup)
        self.statvfs = os.statvfs
        self.cache: dict[tuple, tuple] = {}

    def _text(self, *parts) -> str:
        with open(self.proc.joinpath(*map(str, parts)), "rb") as stream:
            return stream.read().decode("utf-8", "replace")

    def meminfo(self) -> dict[str, int]:
        info = {}
        for line in self._text("meminfo").splitlines():
            key, _, value = line.partition(":")
            fields = value.split()
            if fields:
                info[key] = int(fields[0]) * (1024 if fields[1:2] == ["kB"] else 1)
        return info

    def psi(self, kind: str) -> dict | None:
        try:
            text = self._text("pressure", kind)
        except OSError:
            return None
        out = {}
        for line in text.splitlines():
            head, *pairs = line.split()
            out[head] = {k: float(v) for k, v in (pair.split("=", 1) for pair in pairs)}
        return out

    def host(self, disk_path: str) -> Host:
        info = self.meminfo()
        mem, io = self.psi("memory") or {}, self.psi("io") or {}
        disk = self.statvfs(disk_path)
        available, swap = info.get("MemAvailable", 0), info.get("SwapFree", 0)
        return Host(total=info["MemTotal"], available=available, swap_free=swap, headroom=available + swap,
                    mem_full10=mem.get("full", {}).get("avg10"), mem_full60=mem.get("full", {}).get("avg60"),
                    mem_some10=mem.get("some", {}).get("avg10"), io_full10=io.get("full", {}).get("avg10"),
                    io_full60=io.get("full", {}).get("avg60"), disk_free=disk.f_bavail * disk.f_frsize,
                    disk_total=disk.f_blocks * disk.f_frsize)

    def stat(self, pid: int) -> tuple[str, str, int, int, int]:
        """(comm, state, ppid, utime+stime, start time in ticks since boot: field 22)."""
        data = self._text(pid, "stat")
        right = data.rfind(")")
        rest = data[right + 2:].split()
        return data[data.find("(") + 1:right], rest[0], int(rest[1]), int(rest[11]) + int(rest[12]), int(rest[19])

    def cmdline(self, pid: int) -> tuple[str, ...]:
        return tuple(part for part in self._text(pid, "cmdline").split("\0") if part)

    def status(self, pid: int) -> tuple[int, int]:
        """(real uid, RSS + swap in bytes)."""
        uid, size = -1, 0
        for line in self._text(pid, "status").splitlines():
            if line.startswith("Uid:"):
                uid = int(line.split()[1])
            elif line.startswith(("VmRSS:", "VmSwap:")):
                size += int(line.split()[1]) * 1024
        return uid, size

    def cgroup(self, pid: int) -> str:
        lines = self._text(pid, "cgroup").splitlines()
        for line in lines:
            if line.startswith("0::"):
                return line[3:]
        return lines[-1].split(":", 2)[2] if lines else ""

    def terminal(self, pid: int) -> str:
        with open(self.proc / str(pid) / "environ", "rb") as stream:
            return terminal_from_environ(stream.read())

    def write_bytes(self, pid: int) -> int | None:
        try:
            for line in self._text(pid, "io").splitlines():
                if line.startswith("write_bytes:"):
                    return int(line.split()[1])
        except OSError:
            pass
        return None

    def cwd(self, pid: int) -> str:
        try:
            return os.readlink(self.proc / str(pid) / "cwd")
        except OSError:
            return "?"

    def fd_targets(self, pid: int) -> list[str]:
        base = self.proc / str(pid) / "fd"
        targets = []
        for name in os.listdir(base):
            try:
                targets.append(os.readlink(base / name))
            except OSError:
                continue
        return targets

    def boot_time(self) -> float:
        if not hasattr(self, "_boot"):
            self._boot = 0.0
            for line in self._text("stat").splitlines():
                if line.startswith("btime "):
                    self._boot = float(line.split()[1])
        return self._boot

    def current(self, pid: int) -> P | None:
        """The process now at pid, read fresh (for re-verification right before a signal)."""
        try:
            comm, state, ppid, cpu, start = self.stat(pid)
            uid, rss = self.status(pid)
            return P(pid=pid, ppid=ppid, comm=comm, state=state, cpu=cpu, start=start, uid=uid, rss=rss,
                     cmdline=self.cmdline(pid), cgroup=self.cgroup(pid))
        except (OSError, ValueError, IndexError):
            return None

    def cgroup_bytes(self, path: str) -> int | None:
        """Unreclaimable memory of a cgroup: memory.current minus page cache (plus shmem), plus its swap."""
        base = self.cgroot / path.lstrip("/")
        try:
            current = int((base / "memory.current").read_text())
            stat = dict(line.split() for line in (base / "memory.stat").read_text().splitlines() if line.strip())
        except (OSError, ValueError):
            return None
        try:
            swap = int((base / "memory.swap.current").read_text())
        except (OSError, ValueError):
            swap = 0
        return max(current - int(stat.get("file", 0)) + int(stat.get("shmem", 0)), 0) + swap

    def scan(self) -> dict[int, P]:
        procs, seen = {}, set()
        for name in os.listdir(self.proc):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                comm, state, ppid, cpu, start = self.stat(pid)
                uid, rss = self.status(pid)
                key = (pid, start, comm)
                if key not in self.cache:
                    try:
                        terminal = self.terminal(pid)
                    except OSError:
                        terminal = ""
                    self.cache[key] = (self.cmdline(pid), terminal)
                cmdline, terminal = self.cache[key]
                cgroup = self.cgroup(pid)
            except (OSError, ValueError, IndexError):
                continue  # exited mid-scan, or not ours to read
            seen.add(key)
            procs[pid] = P(pid=pid, ppid=ppid, comm=comm, state=state, cpu=cpu, start=start, uid=uid, rss=rss,
                           cmdline=cmdline, cgroup=cgroup, terminal=terminal, wbytes=self.write_bytes(pid))
        for key in [k for k in self.cache if k not in seen]:
            del self.cache[key]
        return procs


# ---------------------------------------------------------------- reading the host (macOS, report-only)

class MacFS:
    """macOS has no cgroups, PSI or pidfds: memory level from the kernel, processes from ps, attribution by
    ancestry only. ps loses argv boundaries, so only the executable name is ever reported. The watchdog never
    signals or holds on a Mac."""

    platform = "darwin"

    def __init__(self):
        self.statvfs = os.statvfs
        self.total = int(self._sysctl("hw.memsize"))

    @staticmethod
    def _sysctl(name: str) -> str:
        return subprocess.check_output(["sysctl", "-n", name], text=True, timeout=5).strip()

    def host(self, disk_path: str) -> Host:
        level = float(self._sysctl("kern.memorystatus_level"))
        disk = self.statvfs(disk_path)
        available = int(self.total * level / 100)
        return Host(total=self.total, available=available, swap_free=0, headroom=available,
                    disk_free=disk.f_bavail * disk.f_frsize, disk_total=disk.f_blocks * disk.f_frsize)

    def scan(self) -> dict[int, P]:
        out = subprocess.check_output(["ps", "-axww", "-o", "pid=,ppid=,uid=,rss=,state=,args="], text=True, timeout=10)
        procs = {}
        for line in out.splitlines():
            parts = line.split(None, 5)
            if len(parts) == 6:
                pid = int(parts[0])
                argv = tuple(parts[5].split())
                procs[pid] = P(pid=pid, ppid=int(parts[1]), comm=os.path.basename(argv[0]) if argv else "",
                               state=parts[4][:1], cpu=0, start=0, uid=int(parts[2]), rss=int(parts[3]) * 1024,
                               cmdline=argv, cgroup="", terminal="", wbytes=None, inexact=True)
        return procs

    def cgroup_bytes(self, path):
        return None

    def cwd(self, pid):
        return "?"

    def fd_targets(self, pid):
        return []

    def boot_time(self):
        return 0.0

    def current(self, pid):
        return None


# ---------------------------------------------------------------- signals (R3: pidfd, re-verified)

class Signaller:
    """Signals only a process that is still the one observed: pidfd first, then start time and cmdline re-read."""

    def __init__(self, fs, pidfd_open=None, send=None):
        self.fs = fs
        self.pidfd_open = pidfd_open or getattr(os, "pidfd_open", None)
        self.send_signal = send or getattr(signal, "pidfd_send_signal", None)

    def available(self) -> bool:
        return bool(self.pidfd_open and self.send_signal and self.fs.platform == "linux")

    def open_verified(self, observed: P) -> int | None:
        try:
            fd = self.pidfd_open(observed.pid)
        except OSError:
            return None
        try:
            if self.fs.stat(observed.pid)[4] == observed.start and self.fs.cmdline(observed.pid) == observed.cmdline:
                return fd
        except (OSError, ValueError, IndexError):
            pass
        self.close(fd)
        return None

    def send(self, fd: int, signum: int) -> bool:
        try:
            self.send_signal(fd, signum)
            return True
        except OSError:
            return False

    @staticmethod
    def close(fd: int) -> None:
        try:
            os.close(fd)
        except OSError:
            pass


# ---------------------------------------------------------------- messages (async hc send)

class Messenger:
    """Queues `hc send` calls and runs them on one background thread, so a stop never waits on a message."""

    def __init__(self, hc: str, log, runner=subprocess.run, threaded: bool = True, maxsize: int = 200):
        local = HOME / ".local/bin" / hc
        self.hc = shutil.which(hc) or (str(local) if "/" not in hc and local.is_file() else hc)
        self.log, self.runner = log, runner
        self.queue: queue.Queue = queue.Queue(maxsize)
        self.dropped = 0
        env = dict(os.environ)
        runtime = f"/run/user/{os.getuid()}"
        if "XDG_RUNTIME_DIR" not in env and os.path.isdir(runtime):
            env["XDG_RUNTIME_DIR"] = runtime  # hc finds the Herdr core's socket there
        self.env = env
        self.threaded = threaded
        self.thread: threading.Thread | None = None
        self.ensure_running()

    def alive(self) -> bool:
        return not self.threaded or bool(self.thread and self.thread.is_alive())

    def ensure_running(self) -> None:
        if self.threaded and not self.alive():
            self.thread = threading.Thread(target=self._loop, name="hc-send", daemon=True)
            self.thread.start()

    def send(self, terminal: str, text: str, fallback: tuple | None = None) -> None:
        try:
            self.queue.put_nowait((terminal, text, fallback))
        except queue.Full:
            self.dropped += 1

    def _loop(self) -> None:
        while True:
            item = self.queue.get()
            try:
                self.deliver(item)
            except Exception as exc:  # one bad message must never stop the sender
                try:
                    self.log("message failed", error=type(exc).__name__)
                except Exception:
                    pass

    def drain(self) -> None:
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return
            self.deliver(item)

    def deliver(self, item: tuple) -> None:
        terminal, text, fallback = item
        if self.dropped:
            text += f"\n({self.dropped} earlier messages were dropped: the send queue was full.)"
            self.dropped = 0
        try:
            result = self.runner([self.hc, "send", terminal, printable(text)[:3500]], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=20, env=self.env)
            ok = result.returncode == 0
        except Exception:
            ok = False
        self.log("message", to=terminal, ok=ok)
        if not ok and fallback:
            self.send(*fallback)


# ---------------------------------------------------------------- small helpers

def fit(points, now: float, window: float) -> tuple[float, float, float] | None:
    """Least squares over samples in the last `window` seconds: (slope per second, R^2, span seconds)."""
    xs, ys = [], []
    for t, y in points:
        if t >= now - window - 1e-6:
            xs.append(t)
            ys.append(y)
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    if sxx <= 0:
        return None
    return sxy / sxx, (sxy * sxy / (sxx * syy) if syy > 0 else 0.0), xs[-1] - xs[0]


def gb(value: float) -> str:
    return f"{value / GB:.1f} GB"


def minutes(value: float) -> str:
    if not math.isfinite(value):
        return "not projected"
    value = max(value, 0)
    return f"{int(value // 60)}h{int(value % 60):02d}m" if value >= 60 else f"{value:.0f} min"


def write_json_atomic(path: Path, data) -> None:
    """Write via a temp file and rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
        os.replace(staged, path)
    except BaseException:
        try:
            os.unlink(staged)
        except OSError:
            pass
        raise


class Unit:
    """A unit of work: a gate scope, or the process tree below an agent's direct child (or a daemon's root)."""

    def __init__(self, key: str, kind: str, cgroup: str, samples: int):
        self.key, self.kind, self.cgroup = key, kind, cgroup
        self.members: list[int] = []
        self.root: P | None = None
        self.owner: dict = {"terminal": "", "via": "unowned"}
        self.size = self.peak = 0
        self.hist: collections.deque = collections.deque(maxlen=samples)
        self.born = 0.0
        self.writes: dict[int, int] = {}
        self.growth: str | None = None
        self.leak = False
        self.leak_fit = (0.0, 0.0)
        self.slope = self.r2 = 0.0
        self.window_min = 0.0
        self.stage = 0
        self.runaway = False
        self.proj = INF
        self.sent: dict[str, float] = {}

    @property
    def who(self) -> str:
        return self.owner.get("terminal") or "unowned"


# ---------------------------------------------------------------- the watchdog

class Watchdog:
    def __init__(self, cfg: dict, fs, messenger: Messenger, signaller: Signaller, log,
                 gate_state: Path | None = None, pid: int | None = None, observe_only: bool = False):
        self.cfg, self.fs, self.messenger, self.signaller, self.log = cfg, fs, messenger, signaller, log
        self.gate_state = gate_state or XDG_STATE / "resource-gate"
        self.pid = pid or os.getpid()
        self.uid = os.getuid()
        self.mac = fs.platform != "linux"
        self.observe_only = observe_only
        self.enforce_signals = bool(cfg["enforce_signals"]) and signaller.available() and not observe_only
        self.enforce_hold = bool(cfg["enforce_hold"]) and not self.mac and not observe_only
        self.protected_patterns = BUILTIN_PROTECTED + list(cfg["protected"])
        self.agent_names = set(cfg["agent_names"])
        self.units: dict[str, Unit] = {}
        self.procs: dict[int, P] = {}
        self.host: Host | None = None
        self.host_level = 0
        self.table_at: float | None = None
        self.last_full: float | None = None
        longest = max(cfg["leak_window_min"], cfg["sustained_window_min"], cfg["fast_window_min"]) * 60
        self.samples = int(longest / cfg["full_tick_s"]) + 10
        self.disk_hist: collections.deque = collections.deque(maxlen=self.samples)
        self.host_reasons: list[str] = []
        self.host_proj = INF
        self.prev_writes: dict[tuple, int] = {}
        self.write_interval: float | None = None
        self.proc_hist: dict[tuple, collections.deque] = {}
        self.first_scan_at: float | None = None
        self.disk_assessed: tuple | None = None
        self.psi_high_since: float | None = None
        self.term_activity: dict[str, tuple[int, float]] = {}
        self.live_terminals: set[str] = set()
        self.pending: list[dict] = []
        self.declined: set[tuple] = set()
        self.last_stop = -INF
        self.holding = False
        self.hold_failed = False
        self.hold_written = -INF
        self.clear_failed = False
        self.clear_retry_at = -INF
        self.calm_since: float | None = None
        self.events: collections.deque = collections.deque(maxlen=2000)
        self.du_sizes: dict[str, tuple[float, int]] = {}
        self.du_next = 0.0
        self.du_thread: threading.Thread | None = None
        self.adopt_pending = True  # an earlier run's hold is looked at on the first decision, with that tick's clock

    # ------------------------------------------------ host signals, every light tick

    def light_tick(self, now: float) -> None:
        self.host = self.fs.host(self.cfg["disk_path"])
        full10 = self.host.mem_full10
        if full10 is not None and full10 > self.cfg["stop_psi_full_avg10"]:
            self.psi_high_since = self.psi_high_since if self.psi_high_since is not None else now
        else:
            self.psi_high_since = None
        self.reap_pending(now)

    # ------------------------------------------------ unit table, every full tick

    def thrashing(self) -> bool:
        full10 = self.host.mem_full10 if self.host else None
        return full10 is not None and full10 >= self.cfg["thrash_skip_psi_full_avg10"]

    def full_tick(self, now: float) -> None:
        if self.host is None:
            self.light_tick(now)
        self.disk_hist.append((now, self.host.disk_free))
        if self.thrashing() and self.table_at is not None and now - self.table_at < self.cfg["max_cached_table_s"]:
            self.log("full scan skipped: memory thrashing, acting on the cached unit table",
                     psi_full_avg10=self.host.mem_full10)
            return
        self.procs = self.fs.scan()
        if self.first_scan_at is None:
            self.first_scan_at = now
        self.build_units(now)
        self.table_at = now
        self.last_full = now
        self.messenger.ensure_running()
        self.track_terminals(now)
        self.maybe_du(now)

    def is_agent(self, p: P) -> bool:
        if not p.cmdline:
            return p.comm in self.agent_names
        first = os.path.basename(p.cmdline[0])
        if first in self.agent_names or p.comm in self.agent_names:
            return True
        if INTERPRETERS.match(first) and len(p.cmdline) > 1:
            script = p.cmdline[1]
            return (os.path.basename(script) in self.agent_names or "/@anthropic-ai/claude-code/" in script
                    or "/@openai/codex/" in script)
        return False

    def protected(self, p: P, parent: P | None = None) -> str | None:
        """Why this process must never be signalled, or None. `parent` (a fresh read) overrides the scan table's."""
        if p.pid <= 2 or p.pid == self.pid:
            return "init or the watchdog itself"
        if p.uid != self.uid:
            return "runs as another user"
        if not p.cmdline:
            return "kernel thread"
        for name in p.names():
            for pattern in self.protected_patterns:
                if fnmatch.fnmatchcase(name, pattern):
                    return f"protected ({pattern})"
        if self.is_agent(p):
            return "agent"
        parent = parent or self.procs.get(p.ppid)
        if parent and self.is_agent(parent) and p.comm in SHELLS:
            return "an agent's shell"
        if any("resource-gate" in a or "runaway-watch" in a for a in p.cmdline[:3]):
            return "gate or watchdog"
        cur, steps = self.procs.get(self.pid), 0
        while cur and steps < 64:
            if cur.pid == p.pid:
                return "an ancestor of the watchdog"
            cur, steps = self.procs.get(cur.ppid), steps + 1
        return None

    def boundary(self, parent: P, child: P) -> bool:
        return parent.pid <= 1 or parent.uid != child.uid or self.is_agent(parent) or any(
            fnmatch.fnmatchcase(name, pattern) for name in parent.names() for pattern in MANAGERS)

    def tree_root(self, p: P) -> P:
        cur, steps = p, 0
        while steps < 256:
            parent = self.procs.get(cur.ppid)
            if parent is None or self.boundary(parent, cur) or parent.cgroup != cur.cgroup:
                return cur
            cur, steps = parent, steps + 1
        return cur

    def read_leases(self) -> dict[int, dict]:
        """Gate leases by holder pid. Untrusted data: only known fields, validated, truncated."""
        leases = {}
        try:
            paths = sorted(self.gate_state.glob("*.json"))
        except OSError:
            return leases
        for path in paths:
            if path.name.startswith("wait-"):
                continue
            raw = read_state_json(path, LEASE_MAX_BYTES)
            if not isinstance(raw, dict) or str(raw.get("pool", "")).startswith("wait:"):
                continue
            pid, started = raw.get("pid"), epoch(raw.get("started"))
            if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid < 2 ** 22 or started is None:
                continue  # a lease without a sane pid and start time is skipped
            terminal = str(raw.get("terminal") or "")
            slot = raw.get("slot")
            leases[pid] = {
                "pool": str(raw.get("pool", ""))[:20],
                "slot": slot if isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot < 1000 else None,
                "pid": pid, "terminal": terminal if TERMINAL.fullmatch(terminal) else "",
                "name": str(raw.get("name", ""))[:60], "started": started,
            }
        return leases

    def started_at(self, p: P) -> float | None:
        boot = self.fs.boot_time()
        return boot + p.start / CLK_TCK if boot and p.start is not None else None

    def lease_trusted(self, lease: dict, holder: P) -> bool:
        """The holder pid must be the process that wrote the lease: started this boot, and no later than 1 s after
        the lease's time (clock-tick rounding). Unverifiable means untrusted: ownership then comes from the
        environment or ancestry instead."""
        started, boot, holder_start = lease["started"], self.fs.boot_time(), self.started_at(holder)
        if not boot or holder_start is None:
            return False
        return started >= boot and holder_start <= started + 1

    def lease_for(self, pid: int, leases: dict[int, dict]) -> dict | None:
        cur, steps = self.procs.get(pid), 0
        while cur and steps < 32:
            if cur.pid in leases:
                return leases[cur.pid] if self.lease_trusted(leases[cur.pid], cur) else None
            cur, steps = self.procs.get(cur.ppid), steps + 1
        return None

    def attribute(self, pid: int, leases: dict[int, dict]) -> dict:
        """Owner of a process: 1 gate scope -> lease, 2 its own HC_TERMINAL_ID, 3 nearest agent ancestor's, 4 unowned."""
        p = self.procs[pid]
        lease = self.lease_for(pid, leases) if GATE_SCOPE.search(p.cgroup or "") else None
        if lease and lease["terminal"]:
            return {"terminal": lease["terminal"], "via": "gate lease", "lease": lease}
        extra = {"lease": lease} if lease else {}
        if p.terminal:
            return {"terminal": p.terminal, "via": "its environment", **extra}
        cur, steps = self.procs.get(p.ppid), 0
        while cur and cur.pid > 1 and steps < 64:
            if self.is_agent(cur):
                return {"terminal": cur.terminal, "via": f"agent ancestor {cur.comm} pid {cur.pid}", "agent": cur.pid, **extra}
            cur, steps = self.procs.get(cur.ppid), steps + 1
        return {"terminal": "", "via": f"unowned (uid {p.uid}, {p.command()[:80]})", **extra}

    def build_units(self, now: float) -> None:
        leases = self.read_leases()
        groups: dict[str, tuple[str, str, list[int]]] = {}
        for p in self.procs.values():
            if p.pid <= 2 or p.pid == self.pid or (not p.cmdline and not p.rss):
                continue
            if GATE_SCOPE.search(p.cgroup or ""):
                key, kind = "scope:" + p.cgroup, "scope"
            else:
                root = self.tree_root(p)
                key, kind = f"tree:{root.pid}:{root.start}", "tree"
            groups.setdefault(key, (kind, p.cgroup, []))[2].append(p.pid)
        interval = now - self.last_full if self.last_full else None
        self.write_interval = interval
        writes_now = {}
        units = {}
        for key, (kind, cgroup, members) in groups.items():
            unit = self.units.get(key)
            if unit is None:
                unit = Unit(key, kind, cgroup, self.samples)
                unit.born = now
                if now == self.first_scan_at:  # already running when the watchdog started: not in startup
                    starts = [self.started_at(self.procs[pid]) for pid in members]
                    unit.born = min([t for t in starts if t is not None] or [now])
            unit.members = members
            member_set = set(members)
            roots = [self.procs[pid] for pid in members if self.procs[pid].ppid not in member_set]
            unit.root = min(roots or [self.procs[members[0]]], key=lambda p: (p.start or 0, p.pid))
            unit.owner = self.attribute(unit.root.pid, leases)
            size = self.fs.cgroup_bytes(cgroup) if kind == "scope" else None
            unit.size = size if size is not None else sum(self.procs[pid].rss for pid in members)
            unit.peak = max(unit.peak, unit.size)
            unit.hist.append((now, unit.size))
            unit.writes = {}
            for pid in members:
                p = self.procs[pid]
                if p.wbytes is not None:
                    writes_now[(pid, p.start)] = p.wbytes
                    unit.writes[pid] = max(p.wbytes - self.prev_writes.get((pid, p.start), p.wbytes), 0)
            units[key] = unit
        self.prev_writes = writes_now
        self.units = units
        self.track_processes(now)
        ram = self.host.total
        for unit in units.values():
            self.classify_growth(unit, now, ram)

    def track_processes(self, now: float) -> None:
        """RSS history per process *in its unit*: keyed by pid, start time and unit, for processes big enough to
        explain a unit's growth. A history is dropped the first scan its key is missing, so a process that changes
        unit (or leaves and comes back) starts from a new baseline: growth only counts time spent in that unit."""
        seen = set()
        for unit in self.units.values():
            for pid in unit.members:
                p = self.procs[pid]
                key = (p.pid, p.start, unit.key)
                hist = self.proc_hist.get(key)
                if hist is None:
                    if p.rss < 32 * 2 ** 20:
                        continue
                    hist = self.proc_hist[key] = collections.deque(maxlen=self.samples)
                hist.append((now, p.rss))
                seen.add(key)
        for key in [k for k in self.proc_hist if k not in seen]:
            del self.proc_hist[key]

    def process_growth(self, p: P, unit: Unit, window: float) -> int:
        """How much this process grew inside `unit` over the `window` seconds up to its latest sample (the unit
        table may be cached while the host thrashes)."""
        hist = self.proc_hist.get((p.pid, p.start, unit.key))
        if not hist:
            return 0
        last = hist[-1][0]
        first = next((rss for t, rss in hist if t >= last - window - 1e-6), hist[-1][1])
        return hist[-1][1] - first

    def classify_growth(self, unit: Unit, now: float, ram: int) -> None:
        c = self.cfg
        unit.growth, unit.leak, unit.slope, unit.r2, unit.window_min = None, False, 0.0, 0.0, 0.0
        slack = 1.5 * c["full_tick_s"]
        # Samples from a unit's startup grace are left out of every fit: a test run ramping up its workers is
        # not a leak, however steep the ramp.
        settled = unit.born + c["startup_grace_min"] * 60
        hist = [(t, y) for t, y in unit.hist if t >= settled]

        def covered(window_s, result):
            return result is not None and result[2] >= window_s - slack

        def still_growing(window_s, threshold):
            recent = fit(hist, now, window_s / 2)
            return recent is not None and recent[0] > threshold / 2

        window = c["leak_window_min"] * 60
        result = fit(hist, now, window)
        if (covered(window, result) and result[0] * 3600 >= c["leak_slope_gb_h"] * GB and result[1] >= c["leak_r2"]
                and unit.size >= c["leak_size_pct"] / 100 * ram):
            unit.leak, unit.leak_fit = True, (result[0], result[1])
            unit.growth, unit.slope, unit.r2, unit.window_min = "steady leak", result[0], result[1], c["leak_window_min"]
        window = c["sustained_window_min"] * 60
        result = fit(hist, now, window)
        threshold = c["sustained_slope_gb_h"] * GB / 3600
        if (covered(window, result) and result[0] > threshold and result[1] > c["sustained_r2"]
                and still_growing(window, threshold)):
            unit.growth, unit.slope, unit.r2, unit.window_min = "sustained growth", result[0], result[1], c["sustained_window_min"]
        window = c["fast_window_min"] * 60
        result = fit(hist, now, window)
        threshold = c["fast_slope_gb_min"] * GB / 60
        if (covered(window, result) and result[0] > threshold and result[1] >= c["fast_r2"]
                and still_growing(window, threshold)):
            unit.growth, unit.slope, unit.r2, unit.window_min = "fast growth", result[0], result[1], c["fast_window_min"]

    def track_terminals(self, now: float) -> None:
        live = set()
        for p in self.procs.values():
            if p.terminal and self.is_agent(p):
                live.add(p.terminal)
                cpu, since = self.term_activity.get(p.terminal, (None, now))
                self.term_activity[p.terminal] = (p.cpu, now if cpu is None or p.cpu != cpu else since)
        self.live_terminals = live
        for terminal in [t for t in self.term_activity if t not in live]:
            del self.term_activity[terminal]

    def owner_reachable(self, terminal: str, now: float) -> bool:
        if not terminal or terminal not in self.live_terminals:
            return False
        return now - self.term_activity[terminal][1] < self.cfg["owner_idle_min"] * 60

    # ------------------------------------------------ deciding, every light tick

    def evaluate(self, now: float) -> None:
        c, host = self.cfg, self.host
        if host is None or not self.units:
            return
        ram, headroom = host.total, host.headroom
        rate = sum(u.slope for u in self.units.values() if u.growth and u.slope > 0)
        host_proj = headroom / rate / 60 if rate > 0 else INF
        critical, warn = [], []
        if headroom < c["stop_headroom_pct"] / 100 * ram:
            critical.append(f"available memory + free swap {gb(headroom)} is under {c['stop_headroom_pct']:g}% of RAM")
        if self.psi_high_since is not None and now - self.psi_high_since >= c["stop_psi_sustain_s"]:
            critical.append(f"memory pressure (full, avg10) {host.mem_full10:.0f}% has stayed over "
                            f"{c['stop_psi_full_avg10']:g}% for {now - self.psi_high_since:.0f} s")
        if host_proj < c["warn_projection_min"]:
            warn.append(f"growing units project memory exhaustion in {minutes(host_proj)}")
        if host.mem_full60 is not None and host.mem_full60 > c["warn_psi_full_avg60"]:
            warn.append(f"memory pressure (full, avg60) {host.mem_full60:.0f}% is over {c['warn_psi_full_avg60']:g}%")
        self.host_level = STOP if critical else WARN if warn else NOTICE if host_proj < c["notice_projection_min"] else 0
        self.host_reasons = critical + warn
        self.host_proj = host_proj
        for unit in self.units.values():
            unit.proj = headroom / unit.slope / 60 if unit.growth and unit.slope > 0 else INF
            proj = min(unit.proj, host_proj) if unit.growth else INF
            unit.runaway = bool(unit.growth) and (unit.size > c["runaway_size_pct"] / 100 * ram
                                                  or unit.proj < c["runaway_projection_min"]) and proj < c["runaway_projection_min"]
            if unit.runaway and self.host_level == STOP:
                stage = STOP
            elif unit.growth and (proj < c["warn_projection_min"] or self.host_level >= WARN):
                stage = WARN
            elif unit.leak or (unit.growth and proj < c["notice_projection_min"]):
                stage = NOTICE
            else:
                stage = 0
            unit.stage = stage
            if stage in (NOTICE, WARN):
                self.report_unit(unit, stage, now, proj)
        runaways = [u for u in self.units.values() if u.stage == STOP]
        self.declined = {d for d in self.declined if d[2] == self.table_at}
        if runaways and now - self.last_stop >= c["min_stop_interval_s"]:
            candidates = []
            for unit in runaways:
                target, why_not = self.stop_target(unit, now)
                if target is None:
                    self.report_unstoppable(unit, now, why_not)
                elif (target.pid, target.start, self.table_at) not in self.declined:
                    candidates.append((unit, target))
            # Strongest evidence first: an hour-long steady leak, then 10-minute growth, then the fast path.
            evidence = {"steady leak": 3, "sustained growth": 2, "fast growth": 1}
            candidates.sort(key=lambda ut: (ut[0].leak, evidence.get(ut[0].growth, 0), ut[0].slope), reverse=True)
            for unit, target in candidates:
                if self.stop(unit, target, now, critical) or not self.enforce_signals:
                    self.last_stop = now
                    break
                # Declined (gone, moved, now protected): not retried until the next scan; try the next one.
                self.declined.add((target.pid, target.start, self.table_at))
        disk = self.disk_reasons()
        self.update_hold((self.host_reasons if self.host_level >= WARN else []) + disk, now, runaways)
        self.evaluate_disk(now, bool(disk))

    # ------------------------------------------------ reporting

    def due(self, unit: Unit, key: str, now: float) -> bool:
        """NOTICE once per unit; WARN and STOP repeat every message_repeat_min while they last."""
        last = unit.sent.get(key)
        return last is None or (not key.startswith("notice") and now - last >= self.cfg["message_repeat_min"] * 60)

    def deliver(self, unit: Unit, key: str, compose, coordinator_too: bool, now: float) -> None:
        """Owner and/or coordinator; everything is also logged. `compose` builds the text only once the report is
        due, so a suppressed report costs nothing."""
        if not self.due(unit, key, now):
            return
        unit.sent[key] = now
        text = compose()
        terminal = unit.owner.get("terminal") or ""
        coordinator = self.cfg["coordinator"]
        reachable = self.owner_reachable(terminal, now) if terminal else False
        self.log("report", key=key, unit=unit.key, owner=terminal or None, owner_reachable=reachable, text=text)
        self.events.append({"t": now, "kind": key.split(":")[0], "key": key, "unit": unit.key, "owner": terminal,
                            "text": text})
        fallback = (coordinator, text) if coordinator and coordinator != terminal else None
        if terminal:
            self.messenger.send(terminal, text, fallback=None if coordinator_too or not reachable else fallback)
        if coordinator and coordinator != terminal and (coordinator_too or not reachable):
            self.messenger.send(coordinator, text)

    def mode(self, enforced: bool) -> str:
        return "" if enforced else " (report-only)"

    def describe(self, unit: Unit, now: float, proj: float | None = None) -> list[str]:
        host, root, owner = self.host, unit.root, unit.owner
        lease = owner.get("lease")
        what = f"What: pid {root.pid} {root.command()[:200]}, cwd {redact(self.fs.cwd(root.pid))}"
        if unit.kind == "scope":
            count = len(unit.members)
            what += f", gate scope {unit.cgroup.rsplit('/', 1)[-1]} ({count} process{'es' if count != 1 else ''})"
        if lease:
            slot = f"{lease['pool']}-{lease['slot']}" if lease["slot"] else lease["pool"]
            what += f"; gate lease {slot} '{redact(lease['name'])}', started {minutes((now - lease['started']) / 60)} ago"
        what += f"; owner {owner.get('terminal') or 'none'} (via {owner['via']})."
        if lease and lease["pool"] == "job" and JOB_NAME.fullmatch(lease["name"]) and redact(lease["name"]) == lease["name"]:
            what += (f" Log: {self.gate_state / 'jobs' / (lease['name'] + '.log')} "
                     f"(or journalctl --user -u gate-job-{lease['name']}).")
        growth = (f", {unit.growth} {unit.slope * 3600 / GB:.2f} GB/h over {unit.window_min:g} min (R² {unit.r2:.2f})"
                  if unit.growth else ", not growing")
        psi = ""
        if host.mem_full10 is not None:
            psi = f"; memory pressure full {host.mem_full10:.0f}%/{host.mem_full60:.0f}% (avg10/avg60)"
            if host.io_full60 is not None:
                psi += f", IO full {host.io_full60:.0f}% (avg60)"
        why = (f"Why: {gb(unit.size)} now ({100 * unit.size / host.total:.0f}% of RAM){growth}; host has "
               f"{gb(host.available)} available + {gb(host.swap_free)} swap free{psi}; projected exhaustion "
               f"{minutes(proj if proj is not None else unit.proj)}.")
        lines = [what, why]
        if unit.leak:
            lines.append(f"Suspected leak: {unit.leak_fit[0] * 3600 / GB:.2f} GB/h steadily for "
                         f"{self.cfg['leak_window_min']:g} min (R² {unit.leak_fit[1]:.2f}).")
        lines.append(f"Peak: {gb(unit.peak)}.")
        return lines

    @staticmethod
    def rerun_hint() -> str:
        return ("Rerun: give it a memory cap (gate job --mem 10G NAME '<cmd>' where the gate supports --mem), split it "
                "into smaller batches, use fewer workers (jest --runInBand or --maxWorkers=2), or wait until "
                "`gate status` shows room.")

    def report_unit(self, unit: Unit, stage: int, now: float, proj: float) -> None:
        def compose() -> str:
            if stage == WARN:
                head = "memory is running out and this unit is growing (" + ("; ".join(self.host_reasons) or unit.growth) + ")"
            elif unit.leak:
                head = "this unit has grown steadily for an hour and is a suspected leak"
            else:
                head = f"this unit keeps growing ({unit.growth}) toward memory exhaustion"
            return "\n".join([f"runaway-watch on {HOST}: {STAGE[stage]} - {head}.", *self.describe(unit, now, proj),
                              "Nothing has been stopped. " + self.rerun_hint()])
        self.deliver(unit, f"{STAGE[stage].lower()}:mem", compose, coordinator_too=stage >= WARN, now=now)

    def report_unstoppable(self, unit: Unit, now: float, why_not: str) -> None:
        key = "stop:unexplained" if why_not.startswith("no stoppable process") else "stop:unstoppable"
        self.deliver(unit, key, lambda: "\n".join([
            f"runaway-watch on {HOST}: STOP-level runaway, but nothing was selected: {why_not}. Nothing is killed. "
            "Needs a person.", *self.describe(unit, now)]),
            coordinator_too=True, now=now)

    # ------------------------------------------------ memory stop

    def stop_target(self, unit: Unit, now: float) -> tuple[P | None, str]:
        """One process whose own growth over the qualifying window explains at least half the unit's, or a reason
        why there is none. A unit is never stopped wholesale and never on its size alone."""
        members = [self.procs[pid] for pid in unit.members if pid in self.procs]
        eligible = [p for p in members if not self.protected(p)]
        if not eligible:
            reasons = sorted({self.protected(p) or "gone" for p in members})
            return None, f"everything in it is protected ({', '.join(reasons)})"
        window = unit.window_min * 60
        grown = {p.pid: self.process_growth(p, unit, window) for p in eligible}
        best = max(eligible, key=lambda p: grown[p.pid])
        needed = 0.5 * unit.slope * window
        if grown[best.pid] <= 0 or grown[best.pid] < needed:
            return None, (f"no stoppable process explains its growth (largest: pid {best.pid} grew "
                          f"{gb(max(grown[best.pid], 0))} of the unit's {gb(unit.slope * window)} in {unit.window_min:g} min)")
        return best, ""

    def stop(self, unit: Unit, target: P, now: float, reasons: list[str]) -> bool:
        """SIGTERM one target (when enforcing) and report it. True only if SIGTERM was actually sent."""
        enforced, grace = self.enforce_signals, self.cfg["term_grace_s"]
        signalled, why_not = False, ""
        if enforced:
            fd = self.signaller.open_verified(target)
            if fd is None:
                why_not = "it exited or its pid now names another process"
            else:
                fresh, why_not = self.still_the_target(target, unit.key)
                if fresh is not None and self.signaller.send(fd, signal.SIGTERM):
                    self.pending.append({"fd": fd, "pid": target.pid, "observed": target, "unit": unit.key,
                                         "deadline": now + grace})
                    signalled = True
                else:
                    why_not = why_not or "the signal could not be sent"
                    self.signaller.close(fd)
            if not signalled:
                self.log(f"SIGTERM declined: {why_not}", pid=target.pid)
        self.events.append({"t": now, "kind": "stop-action", "unit": unit.key, "targets": [target.pid],
                            "enforced": enforced, "signalled": [target.pid] if signalled else []})

        def compose() -> str:
            if not enforced:
                action = (f"WOULD send SIGTERM to pid {target.pid}, then SIGKILL after {grace:g} s. "
                          "Nothing was stopped: enforcement is off.")
            elif signalled:
                action = f"Sent SIGTERM to pid {target.pid}; SIGKILL follows in {grace:g} s if it is still the same process."
            else:
                action = f"Did not signal pid {target.pid}: {why_not}. Nothing was stopped."
            return "\n".join([f"runaway-watch on {HOST}: STOP{self.mode(enforced)} - {'; '.join(reasons)}.", action,
                              *self.describe(unit, now), self.rerun_hint()])
        self.deliver(unit, "stop:mem" if signalled or not enforced else "stop:declined", compose, coordinator_too=True,
                     now=now)
        return signalled

    def still_the_target(self, observed: P, unit_key: str) -> tuple[P | None, str]:
        """Read the process fresh, right before a signal (the pidfd is already held): (fresh, "") only if it is the
        same image (start time, argv), still not protected (judged with a fresh read of its parent too), and still
        in the unit it was selected from. Anything that cannot be established is a reason to decline."""
        fresh = self.fs.current(observed.pid)
        if fresh is None:
            return None, "it exited"
        if fresh.start != observed.start:
            return None, "its pid now names another process"
        if fresh.cmdline != observed.cmdline:
            return None, "it now runs a different program"
        parent = self.fs.current(fresh.ppid) if fresh.ppid > 0 else None
        if fresh.ppid > 0 and parent is None:
            return None, "its parent could not be read"
        reason = self.protected(fresh, parent)
        if reason:
            return None, f"it is now {reason}"
        if not self.in_unit(fresh, unit_key):
            return None, "it is no longer in the selected unit"
        return fresh, ""

    def in_unit(self, fresh: P, unit_key: str) -> bool:
        """Does a freshly read process still belong to `unit_key`: the same gate scope, or (for a process tree) the
        unit's root still among its fresh ancestors within the same cgroup."""
        if unit_key.startswith("scope:"):
            return bool(GATE_SCOPE.search(fresh.cgroup or "")) and unit_key == "scope:" + fresh.cgroup
        try:
            _, root_pid, root_start = unit_key.split(":")
            root_pid, root_start = int(root_pid), int(root_start)
        except ValueError:
            return False
        cur, steps = fresh, 0
        while cur is not None and steps < 256:
            if cur.cgroup != fresh.cgroup:
                return False
            if cur.pid == root_pid:
                return cur.start == root_start
            if cur.ppid <= 0:
                return False
            cur, steps = self.fs.current(cur.ppid), steps + 1
        return False

    def reap_pending(self, now: float) -> None:
        keep = []
        for item in self.pending:
            if now < item["deadline"]:
                keep.append(item)
                continue
            fresh, why_not = self.still_the_target(item["observed"], item["unit"])
            if fresh is None:
                self.log(f"SIGKILL aborted: {why_not}", pid=item["pid"])
            elif self.signaller.send(item["fd"], signal.SIGKILL):
                self.log("SIGKILL after grace period", pid=item["pid"])
            self.signaller.close(item["fd"])
        self.pending = keep

    # ------------------------------------------------ hold flag (R2)

    def hold_table(self) -> str:
        rows = sorted(self.units.values(), key=lambda u: u.size, reverse=True)[:10]
        lines = ["  size    GB/h   owner        pid      command"]
        for u in rows:
            rate = f"{u.slope * 3600 / GB:5.2f}" if u.growth else "    -"
            lines.append(f"  {u.size / GB:5.1f}  {rate}   {u.who[:12]:<12} {u.root.pid:<8} {u.root.command()[:60]}")
        return "\n".join(lines)

    def adopt_hold(self, path: Path, now: float) -> None:
        """A hold left by an earlier run is not cleared at startup. When enforcing, a sane one (ours, `until` in
        (now, now + 1 h]) is adopted: refreshed while pressure lasts, cleared after the usual calm period. Any
        other is left alone; the gate ignores it anyway."""
        hold = read_state_json(path, HOLD_MAX_BYTES)
        if not self.enforce_hold or not isinstance(hold, dict) or hold.get("set_by") != "runaway-watch":
            return
        until = epoch(hold.get("until"))
        if until is not None and now < until <= now + MAX_HOLD_S:
            self.holding = True

    def hold_notice(self, now: float, kind: str, outcome: str, text: str) -> None:
        """The one place that tells the coordinator what happened to the hold."""
        self.events.append({"t": now, "kind": kind, "enforced": self.enforce_hold, "outcome": outcome, "text": text})
        self.log(kind, outcome=outcome)
        if self.cfg["coordinator"]:
            self.messenger.send(self.cfg["coordinator"], text)

    def hold_text(self, outcome: str, reason: str, runaways: list[Unit]) -> str:
        cause = ("A runaway is being handled separately." if runaways else
                 "No unit is a memory runaway right now, so nothing is being stopped.")
        return (f"runaway-watch on {HOST}: {outcome} - {reason}. A hold only affects new gate admissions; running "
                f"work is untouched. {cause} It clears after {self.cfg['hold_clear_after_s']:g} s below the warning "
                f"level, or by itself at expiry.\nUnits by size:\n{self.hold_table()}")

    def update_hold(self, pressure: list[str], now: float, runaways: list[Unit]) -> None:
        path = self.gate_state / HOLD_NAME
        if self.adopt_pending:
            self.adopt_pending = False
            self.adopt_hold(path, now)
        if pressure:
            self.calm_since, self.clear_failed, self.clear_retry_at = None, False, -INF
            reason = "; ".join(pressure)[:200]
            if not self.holding:
                self.holding = True
                if self.enforce_hold:
                    error = self.write_hold(path, reason, now)
                    self.hold_failed = bool(error)
                    outcome = f"hold FAILED: {error}" if error else "hold set"
                else:
                    outcome = "would hold (report-only)"
                self.hold_notice(now, "hold", outcome, self.hold_text(outcome, reason, runaways))
            elif self.enforce_hold and now - self.hold_written >= 60:
                error = self.write_hold(path, reason, now)  # refresh (also the first write of an adopted hold)
                if bool(error) != self.hold_failed:
                    self.hold_failed = bool(error)
                    outcome = f"hold FAILED: {error}" if error else "hold set"
                    self.hold_notice(now, "hold", outcome, self.hold_text(outcome, reason, runaways))
        elif self.holding:
            self.calm_since = self.calm_since if self.calm_since is not None else now
            if now - self.calm_since < self.cfg["hold_clear_after_s"] or now < self.clear_retry_at:
                return
            if not self.enforce_hold:
                self.holding = False
                self.hold_notice(now, "hold-cleared", "the hold WOULD clear now (report-only)",
                                 f"runaway-watch on {HOST}: pressure eased; the hold WOULD clear now (report-only).")
                return
            error = self.clear_hold(path)
            if error:
                self.clear_retry_at = now + 60
                if not self.clear_failed:
                    self.clear_failed = True
                    self.hold_notice(now, "hold-clear-failed", f"clear FAILED: {error}",
                                     f"runaway-watch on {HOST}: pressure eased, but clear FAILED: {error}. Retrying every "
                                     "60 s; the gate ignores the hold once its until passes.")
                return
            self.holding, self.clear_failed, self.hold_failed = False, False, False
            self.hold_notice(now, "hold-cleared", "hold cleared", f"runaway-watch on {HOST}: pressure eased; hold cleared.")

    def write_hold(self, path: Path, reason: str, now: float) -> str | None:
        """Write (or refresh) the hold flag; None on success, else what went wrong. Retried after 60 s."""
        self.hold_written = now
        try:
            write_json_atomic(path, {"reason": reason, "until": now + self.cfg["hold_ttl_s"], "set_by": "runaway-watch",
                                     "set_at": now, "host": HOST})
            return None
        except OSError as exc:
            error = f"{type(exc).__name__}: {exc.strerror or exc}"[:200]
            self.log("could not write the hold flag", error=error)
            return error

    def clear_hold(self, path: Path) -> str | None:
        """Remove our hold flag; None on success (or nothing of ours to remove), else what went wrong."""
        hold = read_state_json(path, HOLD_MAX_BYTES)
        if not isinstance(hold, dict) or hold.get("set_by") != "runaway-watch":
            return None
        try:
            path.unlink()
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"{type(exc).__name__}: {exc.strerror or exc}"[:200]

    # ------------------------------------------------ disk (report-only)

    def disk_reasons(self) -> list[str]:
        free, limit = self.host.disk_free, self.cfg["stop_disk_free_gb"]
        return [f"disk {self.cfg['disk_path']} has {gb(free)} free (under {limit:g} GB)"] if free < limit * GB else []

    def top_writers(self, count: int = 3) -> list[tuple[Unit, P, float]]:
        """The processes with the highest recent write_bytes rate (at least disk_writer_min_mb_s), highest first."""
        if not self.write_interval:
            return []
        rows = [(unit, self.procs[pid], written / self.write_interval) for unit in self.units.values()
                for pid, written in unit.writes.items() if pid in self.procs]
        rows = [row for row in rows if row[2] >= self.cfg["disk_writer_min_mb_s"] * 2 ** 20]
        return sorted(rows, key=lambda row: row[2], reverse=True)[:count]

    def evaluate_disk(self, now: float, critical: bool) -> None:
        """Report which process looks like the writer. Nothing is ever signalled for disk: write_bytes counts writes
        to every filesystem, so the top writer is evidence, not proof. The hold (update_hold) is the only action."""
        c, host = self.cfg, self.host
        # Write rates and the fill-rate fit change only with the unit table, so an unchanged candidate is not
        # reassessed every light tick; crossing the stop line always is.
        assessed = (self.table_at, critical)
        if assessed == self.disk_assessed:
            return
        self.disk_assessed = assessed
        writers = self.top_writers()
        if not writers:
            return
        result = fit(self.disk_hist, now, c["sustained_window_min"] * 60)
        loss = -result[0] if result and result[0] < 0 else 0.0
        proj = host.disk_free / loss / 60 if loss else INF
        stage = STOP if critical else WARN if proj < c["warn_projection_min"] else NOTICE if proj < c["notice_projection_min"] else 0
        if not stage:
            return
        unit = writers[0][0]

        def compose() -> str:
            filling = f", filling at {loss * 3600 / GB:.1f} GB/h (full in {minutes(proj)})" if loss else ""
            named = ", ".join(f"pid {p.pid} ({p.command()[:80]}) {rate / 2 ** 20:.0f} MB/s" for _, p, rate in writers)
            return "\n".join([
                f"runaway-watch on {HOST}: {STAGE[stage]} - disk {c['disk_path']} has {gb(host.disk_free)} free{filling}.",
                f"Top writers: {named}. This is evidence, not proof: write_bytes counts writes to every filesystem.",
                *self.describe(unit, now), self.directories(unit),
                "Nothing is paused or deleted; free space by hand."])
        self.deliver(unit, f"{STAGE[stage].lower()}:disk", compose, coordinator_too=stage >= WARN, now=now)

    def directories(self, unit: Unit) -> str:
        counts: collections.Counter = collections.Counter()
        for pid in unit.members[:50]:
            try:
                targets = self.fs.fd_targets(pid)
            except OSError:
                continue
            for target in targets:
                deleted = target.endswith(" (deleted)")
                target = target[:-10] if deleted else target
                if target.startswith("/") and (not target.startswith(("/dev/", "/proc/", "/sys/")) or target.startswith("/dev/shm/")):
                    counts[os.path.dirname(target) + ("/ (deleted files)" if deleted else "/")] += 1
        top = ", ".join(f"{d} ({n})" for d, n in counts.most_common(5)) or "none open"
        du = "; ".join(f"{d} {gb(size)}" for d, (_, size) in sorted(self.du_sizes.items()))
        return f"Open files in: {redact(top)}." + (f" Configured directories: {du}." if du else "")

    # ------------------------------------------------ logs, du, shutdown

    def maybe_du(self, now: float) -> None:
        if not self.cfg["du_dirs"] or now < self.du_next or (self.du_thread and self.du_thread.is_alive()):
            return
        self.du_next = now + self.cfg["du_interval_min"] * 60

        def run() -> None:
            for directory in self.cfg["du_dirs"]:
                argv = ["du", "-sxk", os.path.expanduser(directory)]
                if LINUX:
                    argv = ["ionice", "-c3", "nice", "-n", "19", *argv]
                try:
                    out = subprocess.run(argv, capture_output=True, text=True, timeout=600).stdout.split()
                    self.du_sizes[directory] = (time.time(), int(out[0]) * 1024)
                except (OSError, subprocess.SubprocessError, ValueError, IndexError):
                    continue

        self.du_thread = threading.Thread(target=run, name="du", daemon=True)
        self.du_thread.start()

    def shutdown(self) -> None:
        for item in self.pending:
            self.signaller.close(item["fd"])


# ---------------------------------------------------------------- service plumbing

class Notifier:
    """sd_notify over the stdlib socket; a no-op outside systemd."""

    def __init__(self):
        address = os.environ.get("NOTIFY_SOCKET", "")
        self.sock = None
        if address:
            self.address = "\0" + address[1:] if address.startswith("@") else address
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

    def __call__(self, message: str) -> None:
        if self.sock:
            try:
                self.sock.sendto(message.encode(), self.address)
            except OSError:
                pass


def stderr_log(event: str, **fields) -> None:
    record = {"t": round(time.time(), 1), "event": event, **fields}
    try:
        print(json.dumps(record, default=str), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def make_watchdog(cfg: dict, observe_only: bool = False) -> Watchdog:
    fs = ProcFS() if LINUX else MacFS()
    return Watchdog(cfg, fs, Messenger(cfg["hc_command"], stderr_log, threaded=not observe_only), Signaller(fs),
                    stderr_log, observe_only=observe_only)


def serve(args: argparse.Namespace) -> int:
    cfg, problems = load_config(Path(args.config))
    if problems:
        stderr_log("invalid config: running with built-in report-only defaults", problems=problems)
    watchdog = make_watchdog(cfg)
    notify = Notifier()
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    stderr_log("started", host=HOST, enforce_signals=watchdog.enforce_signals, enforce_hold=watchdog.enforce_hold,
               platform=watchdog.fs.platform, coordinator=cfg["coordinator"] or None)
    notify("READY=1")
    next_full, frozen = 0.0, False
    while not stopping:
        now = time.time()
        try:
            watchdog.light_tick(now)
            if now >= next_full:
                watchdog.full_tick(now)
                next_full = now + cfg["full_tick_s"]
                if not frozen:
                    gc.collect()
                    gc.freeze()  # startup objects never need scanning again
                    frozen = True
            watchdog.evaluate(now)
        except Exception as exc:  # a bad tick must not kill the watchdog
            stderr_log("tick failed", error=f"{type(exc).__name__}: {exc}"[:300])
        notify("WATCHDOG=1")
        time.sleep(max(0.2, cfg["light_tick_s"] - (time.time() - now)))
    watchdog.shutdown()
    notify("STOPPING=1")
    return 0


def once(args: argparse.Namespace) -> int:
    cfg, problems = load_config(Path(args.config))
    for problem in problems:
        print(f"config: {problem} (using defaults)", file=sys.stderr)
    watchdog = make_watchdog({**cfg, "enforce_signals": False, "enforce_hold": False}, observe_only=True)
    now = time.time()
    watchdog.light_tick(now)
    watchdog.full_tick(now)
    host = watchdog.host
    psi = f", memory PSI full {host.mem_full10}/{host.mem_full60}" if host.mem_full10 is not None else ""
    print(f"{HOST}: {gb(host.available)} available + {gb(host.swap_free)} swap free of {gb(host.total)}{psi}, "
          f"disk {cfg['disk_path']} {gb(host.disk_free)} free")
    print(watchdog.hold_table())
    return 0


def check_config(args: argparse.Namespace) -> int:
    cfg, problems = load_config(Path(args.path))
    for problem in problems:
        print(f"invalid: {problem}")
    print(json.dumps(cfg, indent=2))
    return 1 if problems else 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="runaway-watch", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    for name, func in (("run", serve), ("once", once)):
        p = sub.add_parser(name)
        p.add_argument("--config", default=str(DEFAULT_CONFIG))
        p.set_defaults(func=func)
    p = sub.add_parser("check-config")
    p.add_argument("path", nargs="?", default=str(DEFAULT_CONFIG))
    p.set_defaults(func=check_config)
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())

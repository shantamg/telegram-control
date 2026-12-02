#!/usr/bin/env python3
"""Notice a process group that is eating this host's memory or disk, say who started it, and stop it
before the host runs out (stopping only when enforcement is switched on).

runaway-watch run [--config PATH]       the daemon (systemd: deploy/runaway-watch@.service)
runaway-watch once [--config PATH]      one scan: print host signals and the unit table, act on nothing
runaway-watch check-config [PATH]       validate a config file and print the settings that would apply

Report-only by default: with `enforce_signals` and `enforce_hold` off it logs and messages what it WOULD
do. Thresholds, stages and the reasoning behind them are in docs/runaway-watch.md.
Inputs are /proc, /sys/fs/cgroup, the gate's state directory and this program's own config only; text read
from agents, leases or logs is shown (redacted), never acted on.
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
import struct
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

# ---------------------------------------------------------------- config

# name: (default, type, low, high). Lists hold strings (or ints for ports); bounds apply to their length.
SCHEMA: dict[str, tuple] = {
    "enforce_signals": (False, bool, None, None),   # SIGTERM/SIGKILL/SIGSTOP/SIGCONT for real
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
    "stop_disk_free_gb": (3, float, 0.5, 1000),
    "resume_disk_free_gb": (5, float, 0.5, 1000),
    "disk_writer_min_mb_s": (2, float, 0.1, 10000),
    "term_grace_s": (10, float, 1, 120),
    "min_stop_interval_s": (60, float, 10, 3600),
    "hold_ttl_s": (600, float, 60, 3600),
    "hold_clear_after_s": (120, float, 10, 3600),
    "repeat_window_h": (24, float, 1, 168),
    "repeat_count": (2, int, 1, 20),
    "repeat_factor": (0.5, float, 0.1, 1),
    "owner_idle_min": (10, float, 1, 1440),
    "message_repeat_min": (30, float, 1, 1440),
    "log_tail_lines": (20, int, 0, 100),
    "protected": ([], list, 0, 100),
    "agent_names": (["claude", "codex"], list, 1, 20),
    "postgres_ports": ([5432], list, 1, 10),
    "du_dirs": ([], list, 0, 20),
    "du_interval_min": (10, float, 1, 1440),
}
DEFAULTS = {key: spec[0] for key, spec in SCHEMA.items()}
# Never stopped or paused, whatever the config says. Matched against the command name and argv[0]/argv[1] basenames.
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
            item = int if key == "postgres_ports" else str
            if not isinstance(value, list) or not (low <= len(value) <= high) or not all(
                    isinstance(v, item) and not isinstance(v, bool) for v in value):
                problems.append(f"{key} must be a list of {low}..{high} {item.__name__}s")
            elif item is str and not all(0 < len(v) <= 200 for v in value):
                problems.append(f"{key} entries must be 1..200 characters")
    merged = {**DEFAULTS, **raw} if not problems else DEFAULTS
    if not problems:
        if merged["coordinator"] and not TERMINAL.fullmatch(merged["coordinator"]):
            problems.append("coordinator must be an hc terminal name (letters, digits, _ . : @ / -)")
        if merged["resume_disk_free_gb"] < merged["stop_disk_free_gb"]:
            problems.append("resume_disk_free_gb must be at least stop_disk_free_gb")
        if merged["light_tick_s"] > merged["full_tick_s"]:
            problems.append("light_tick_s must not exceed full_tick_s")
        if merged["warn_projection_min"] > merged["notice_projection_min"]:
            problems.append("warn_projection_min must not exceed notice_projection_min")
        if not all(0 < p < 65536 for p in merged["postgres_ports"]):
            problems.append("postgres_ports must be TCP ports")
    return problems


def load_config(path: Path) -> tuple[dict, list[str]]:
    """The settings to run with and what was wrong. Any problem means built-in defaults, which are report-only."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return dict(DEFAULTS), []
    except OSError as exc:
        return dict(DEFAULTS), [f"cannot stat {path}: {exc.strerror}"]
    problems = []
    if info.st_uid not in (0, os.getuid()):
        problems.append(f"{path} must be owned by root or uid {os.getuid()}, not uid {info.st_uid}")
    if info.st_mode & 0o022:
        problems.append(f"{path} must not be group- or world-writable (mode {info.st_mode & 0o777:o})")
    if not problems:
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            return dict(DEFAULTS), [f"cannot read {path}: {exc}"]
        problems = validate(raw)
        if not problems:
            return {**DEFAULTS, **raw}, []
    return dict(DEFAULTS), problems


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
]
LONG_RUN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
HEX = re.compile(r"[0-9a-fA-F]{32,}")


def _random_looking(text: str) -> bool:
    core = text.strip("=")
    if HEX.fullmatch(core):
        return True
    return (len(core) >= 32 and any(c.isdigit() for c in core) and any(c.isupper() for c in core)
            and any(c.islower() for c in core))


def _long_secret(match: re.Match) -> str:
    run = match.group(0)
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
    __slots__ = ("pid", "ppid", "comm", "state", "cpu", "start", "uid", "rss", "cmdline", "cgroup", "terminal", "wbytes")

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
        return " ".join(self.cmdline) if self.cmdline else f"[{self.comm}]"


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
        self.unix_peers = unix_peers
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

    def socket_inodes(self, pid: int) -> set[int]:
        return {int(t[8:-1]) for t in self.fd_targets(pid) if t.startswith("socket:[") and t.endswith("]")}

    def tcp_inodes(self, pid: int, ports: set[int]) -> set[int]:
        """Inodes of this process's network namespace TCP sockets with a local or remote port in `ports`."""
        found = set()
        for name in ("tcp", "tcp6"):
            try:
                lines = self._text(pid, "net", name).splitlines()[1:]
            except FileNotFoundError:
                continue
            for line in lines:
                fields = line.split()
                if len(fields) > 9 and {int(fields[1].rsplit(":", 1)[1], 16), int(fields[2].rsplit(":", 1)[1], 16)} & ports:
                    found.add(int(fields[9]))
        return found

    def unix_paths(self) -> dict[int, str]:
        paths = {}
        for line in self._text("net", "unix").splitlines()[1:]:
            fields = line.split(None, 7)
            if len(fields) >= 7:
                paths[int(fields[6])] = fields[7].strip() if len(fields) > 7 else ""
        return paths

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


def parse_unix_diag(data: bytes) -> dict[int, int]:
    """Netlink SOCK_DIAG_BY_FAMILY replies for AF_UNIX -> {socket inode: peer inode}. Raises on a netlink error."""
    peers, offset = {}, 0
    while offset + 16 <= len(data):
        length, kind = struct.unpack_from("=IH", data, offset)
        if length < 16:
            break
        if kind == 3:  # NLMSG_DONE
            peers[-1] = -1
            break
        if kind == 2:  # NLMSG_ERROR
            raise OSError("netlink sock_diag error")
        body = data[offset + 16:offset + length]
        if len(body) >= 16:
            inode = struct.unpack_from("=I", body, 4)[0]
            at = 16
            while at + 4 <= len(body):
                attr_len, attr_type = struct.unpack_from("=HH", body, at)
                if attr_len < 4:
                    break
                if attr_type == 2 and attr_len >= 8:  # UNIX_DIAG_PEER
                    peers[inode] = struct.unpack_from("=I", body, at + 4)[0]
                at += (attr_len + 3) & ~3
        offset += (length + 3) & ~3
    return peers


def unix_peers() -> dict[int, int]:
    """Every AF_UNIX socket's peer inode, via netlink sock_diag (what `ss -x` shows), stdlib only."""
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, 4)  # NETLINK_SOCK_DIAG
    try:
        sock.settimeout(2)
        request = struct.pack("=BBHIIIII", socket.AF_UNIX, 0, 0, 0xFFFFFFFF, 0, 4, 0xFFFFFFFF, 0xFFFFFFFF)
        sock.sendto(struct.pack("=IHHII", 16 + len(request), 20, 0x301, 1, 0) + request, (0, 0))
        peers: dict[int, int] = {}
        while -1 not in peers:
            peers.update(parse_unix_diag(sock.recv(1 << 16)))
        del peers[-1]
        return peers
    finally:
        sock.close()


# ---------------------------------------------------------------- reading the host (macOS, report-only)

class MacFS:
    """macOS has no cgroups, PSI or pidfds: memory level from the kernel, processes from ps, attribution by
    ancestry only. The watchdog never signals or holds on a Mac."""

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
                               cmdline=argv, cgroup="", terminal="", wbytes=None)
        return procs

    def cgroup_bytes(self, path):
        return None

    def cwd(self, pid):
        return "?"

    def fd_targets(self, pid):
        return []

    def socket_inodes(self, pid):
        return set()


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
        if threaded:
            threading.Thread(target=self._loop, name="hc-send", daemon=True).start()

    def send(self, terminal: str, text: str, tail=None, fallback: tuple | None = None) -> None:
        """`tail` is a callable giving log lines, appended in the sender thread (owner messages only)."""
        try:
            self.queue.put_nowait((terminal, text, tail, fallback))
        except queue.Full:
            self.dropped += 1

    def _loop(self) -> None:
        while True:
            self.deliver(self.queue.get())

    def drain(self) -> None:
        while True:
            try:
                item = self.queue.get_nowait()
            except queue.Empty:
                return
            self.deliver(item)

    def deliver(self, item: tuple) -> None:
        terminal, text, tail, fallback = item
        if tail:
            try:
                lines = tail()
            except Exception:  # a log we cannot read is simply left out
                lines = []
            if lines:
                text += "\nLast lines of its log (redacted):\n" + "\n".join(lines)
        if self.dropped:
            text += f"\n({self.dropped} earlier messages were dropped: the send queue was full.)"
            self.dropped = 0
        try:
            result = self.runner([self.hc, "send", terminal, text[:3500]], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=20, env=self.env)
            ok = result.returncode == 0
        except (OSError, subprocess.SubprocessError):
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
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    with os.fdopen(fd, "w") as stream:
        json.dump(data, stream)
    os.replace(staged, path)


def signature(cmdline: tuple[str, ...]) -> str:
    """A stable name for 'the same command': program and first two operands, numbers folded."""
    words = [os.path.basename(a) for a in cmdline[:6] if not a.startswith("-")][:3]
    return redact(re.sub(r"\d+", "#", " ".join(words)))[:120] or "?"


class Offenders:
    """Stops (or would-stops) per terminal + command signature, kept for `repeat_window_h`."""

    def __init__(self, path: Path, cfg: dict):
        self.path, self.cfg = path, cfg
        try:
            self.entries = [e for e in json.loads(path.read_text()) if isinstance(e, dict)]
        except (OSError, ValueError, TypeError):
            self.entries = []

    def _count(self, who: str, sig: str, now: float) -> int:
        horizon = now - self.cfg["repeat_window_h"] * 3600
        return sum(1 for e in self.entries if e.get("who") == who and e.get("sig") == sig and e.get("t", 0) >= horizon)

    def factor(self, who: str, sig: str, now: float) -> float:
        return self.cfg["repeat_factor"] if self._count(who, sig, now) >= self.cfg["repeat_count"] else 1.0

    def record(self, who: str, sig: str, now: float, mode: str) -> int:
        horizon = now - self.cfg["repeat_window_h"] * 3600
        self.entries = [e for e in self.entries if e.get("t", 0) >= horizon][-500:]
        self.entries.append({"who": who, "sig": sig, "t": now, "mode": mode})
        try:
            write_json_atomic(self.path, self.entries)
        except OSError:
            pass
        return self._count(who, sig, now)


class Unit:
    """A unit of work: a gate scope, or the process tree below an agent's direct child (or a daemon's root)."""

    def __init__(self, key: str, kind: str, cgroup: str, samples: int):
        self.key, self.kind, self.cgroup = key, kind, cgroup
        self.members: list[int] = []
        self.root: P | None = None
        self.owner: dict = {"terminal": "", "via": "unowned"}
        self.size = self.peak = 0
        self.hist: collections.deque = collections.deque(maxlen=samples)
        self.first_rss: dict[int, int] = {}
        self.writes: dict[int, int] = {}
        self.growth: str | None = None
        self.leak = False
        self.leak_fit = (0.0, 0.0)
        self.slope = self.r2 = 0.0
        self.window_min = 0.0
        self.factor = 1.0
        self.write_rate = 0.0
        self.stage = 0
        self.runaway = False
        self.proj = INF
        self.sent: dict[str, float] = {}
        self.recorded = False
        self.sig = "?"

    @property
    def who(self) -> str:
        return self.owner.get("terminal") or "unowned"


# ---------------------------------------------------------------- the watchdog

class Watchdog:
    def __init__(self, cfg: dict, fs, messenger: Messenger, signaller: Signaller, log,
                 gate_state: Path | None = None, own_state: Path | None = None, pid: int | None = None):
        self.cfg, self.fs, self.messenger, self.signaller, self.log = cfg, fs, messenger, signaller, log
        self.gate_state = gate_state or XDG_STATE / "resource-gate"
        self.own_state = own_state or XDG_STATE / "runaway-watch"
        self.pid = pid or os.getpid()
        self.uid = os.getuid()
        self.mac = fs.platform != "linux"
        self.enforce_signals = bool(cfg["enforce_signals"]) and signaller.available()
        self.enforce_hold = bool(cfg["enforce_hold"]) and not self.mac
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
        self.psi_high_since: float | None = None
        self.term_activity: dict[str, tuple[int, float]] = {}
        self.live_terminals: set[str] = set()
        self.pending: list[dict] = []
        self.paused: list[dict] = []
        self.last_stop = -INF
        self.holding = False
        self.hold_written = -INF
        self.calm_since: float | None = None
        self.events: collections.deque = collections.deque(maxlen=2000)
        self.du_sizes: dict[str, tuple[float, int]] = {}
        self.du_next = 0.0
        self.du_thread: threading.Thread | None = None
        self.offenders = Offenders(self.own_state / "offenders.json", cfg)
        self.adopt_paused()
        self.clear_hold(self.gate_state / HOLD_NAME)  # a hold left by a previous run starts over

    # ------------------------------------------------ host signals, every light tick

    def light_tick(self, now: float) -> None:
        self.host = self.fs.host(self.cfg["disk_path"])
        full10 = self.host.mem_full10
        if full10 is not None and full10 > self.cfg["stop_psi_full_avg10"]:
            self.psi_high_since = self.psi_high_since if self.psi_high_since is not None else now
        else:
            self.psi_high_since = None
        self.reap_pending(now)
        self.resume_paused(now)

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
        self.build_units(now)
        self.table_at = now
        self.last_full = now
        self.track_terminals(now)
        self.check_paused_by_hand()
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

    def protected(self, p: P) -> str | None:
        """Why this process must never be signalled, or None."""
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
        parent = self.procs.get(p.ppid)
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
            try:
                raw = json.loads(path.read_text())
                pid = int(raw["pid"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if not isinstance(raw, dict) or str(raw.get("pool", "")).startswith("wait:"):
                continue
            terminal = str(raw.get("terminal") or "")
            leases[pid] = {
                "pool": str(raw.get("pool", ""))[:20], "slot": raw.get("slot") if isinstance(raw.get("slot"), int) else None,
                "pid": pid, "terminal": terminal if TERMINAL.fullmatch(terminal) else "",
                "name": str(raw.get("name", ""))[:60], "command": redact(str(raw.get("command", ""))[:200]),
                "cwd": str(raw.get("cwd", ""))[:200],
                "started": float(raw["started"]) if isinstance(raw.get("started"), (int, float)) else None,
            }
        return leases

    def lease_for(self, pid: int, leases: dict[int, dict]) -> dict | None:
        cur, steps = self.procs.get(pid), 0
        while cur and steps < 32:
            if cur.pid in leases:
                return leases[cur.pid]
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
        return {"terminal": "", "via": f"unowned (uid {p.uid}, {redact(p.command())[:80]})", **extra}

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
        writes_now = {}
        units = {}
        for key, (kind, cgroup, members) in groups.items():
            unit = self.units.get(key) or Unit(key, kind, cgroup, self.samples)
            unit.members = members
            member_set = set(members)
            roots = [self.procs[pid] for pid in members if self.procs[pid].ppid not in member_set]
            unit.root = min(roots or [self.procs[members[0]]], key=lambda p: (p.start or 0, p.pid))
            unit.owner = self.attribute(unit.root.pid, leases)
            unit.sig = signature(unit.root.cmdline or (unit.root.comm,))
            size = self.fs.cgroup_bytes(cgroup) if kind == "scope" else None
            unit.size = size if size is not None else sum(self.procs[pid].rss for pid in members)
            unit.peak = max(unit.peak, unit.size)
            unit.hist.append((now, unit.size))
            unit.writes = {}
            for pid in members:
                p = self.procs[pid]
                unit.first_rss.setdefault(pid, p.rss)
                if p.wbytes is not None:
                    writes_now[(pid, p.start)] = p.wbytes
                    unit.writes[pid] = max(p.wbytes - self.prev_writes.get((pid, p.start), p.wbytes), 0)
            unit.first_rss = {pid: rss for pid, rss in unit.first_rss.items() if pid in member_set}
            unit.write_rate = sum(unit.writes.values()) / interval if interval else 0.0
            units[key] = unit
        self.prev_writes = writes_now
        self.units = units
        ram = self.host.total
        for unit in units.values():
            self.classify_growth(unit, now, ram)

    def classify_growth(self, unit: Unit, now: float, ram: int) -> None:
        c = self.cfg
        unit.factor = f = self.offenders.factor(unit.who, unit.sig, now)
        unit.growth, unit.leak, unit.slope, unit.r2, unit.window_min = None, False, 0.0, 0.0, 0.0
        slack = 1.5 * c["full_tick_s"]

        def covered(window_s, result):
            return result is not None and result[2] >= window_s - slack

        window = c["leak_window_min"] * 60
        result = fit(unit.hist, now, window)
        if (covered(window, result) and result[0] * 3600 >= f * c["leak_slope_gb_h"] * GB and result[1] >= c["leak_r2"]
                and unit.size >= f * c["leak_size_pct"] / 100 * ram):
            unit.leak, unit.leak_fit = True, (result[0], result[1])
            unit.growth, unit.slope, unit.r2, unit.window_min = "steady leak", result[0], result[1], c["leak_window_min"]
        window = c["sustained_window_min"] * 60
        result = fit(unit.hist, now, window)
        if covered(window, result) and result[0] * 3600 > f * c["sustained_slope_gb_h"] * GB and result[1] > c["sustained_r2"]:
            unit.growth, unit.slope, unit.r2, unit.window_min = "sustained growth", result[0], result[1], c["sustained_window_min"]
        window = c["fast_window_min"] * 60
        result, recent = fit(unit.hist, now, window), fit(unit.hist, now, window / 2)
        if (covered(window, result) and result[0] * 60 > f * c["fast_slope_gb_min"] * GB and result[1] >= c["fast_r2"]
                and recent is not None and recent[0] * 60 > f * c["fast_slope_gb_min"] * GB / 2):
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
            f = unit.factor
            unit.proj = headroom / unit.slope / 60 if unit.growth and unit.slope > 0 else INF
            proj = min(unit.proj, host_proj) if unit.growth else INF
            unit.runaway = bool(unit.growth) and (unit.size > f * c["runaway_size_pct"] / 100 * ram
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
        if runaways and now - self.last_stop >= c["min_stop_interval_s"]:
            candidates = [u for u in runaways if self.stop_targets(u)]
            for unit in runaways:
                if unit not in candidates:
                    self.report_unstoppable(unit, now)
            if candidates:
                self.stop(max(candidates, key=lambda u: (u.slope, u.size)), now, critical)
                self.last_stop = now
        self.update_hold(self.host_level >= WARN, now, runaways)
        self.evaluate_disk(now)

    # ------------------------------------------------ reporting

    def deliver(self, unit: Unit | None, key: str, owner_text: str, coordinator_text: str, coordinator_too: bool,
                now: float, tail: bool = True) -> None:
        """Owner (with its log tail) and/or coordinator (never a log tail); everything is also logged."""
        if unit is not None:
            last = unit.sent.get(key)
            if last is not None and (key.startswith("notice") or now - last < self.cfg["message_repeat_min"] * 60):
                return  # NOTICE once per unit; WARN and STOP repeat while they last
            unit.sent[key] = now
        terminal = unit.owner.get("terminal") if unit else ""
        coordinator = self.cfg["coordinator"]
        reachable = self.owner_reachable(terminal, now) if terminal else False
        self.log("report", key=key, unit=unit.key if unit else None, owner=terminal or None,
                 owner_reachable=reachable, text=coordinator_text)
        self.events.append({"t": now, "kind": key.split(":")[0], "key": key, "unit": unit.key if unit else None,
                            "owner": terminal, "text": coordinator_text})
        fallback = (coordinator, coordinator_text) if coordinator and coordinator != terminal else None
        if terminal:
            self.messenger.send(terminal, owner_text, tail=self.log_tail(unit) if tail and unit else None,
                                fallback=None if coordinator_too or not reachable else fallback)
        if coordinator and coordinator != terminal and (coordinator_too or not reachable):
            self.messenger.send(coordinator, coordinator_text)

    def mode(self, enforced: bool) -> str:
        return "" if enforced else " (report-only)"

    def describe(self, unit: Unit, now: float, proj: float | None = None) -> list[str]:
        host, root, owner = self.host, unit.root, unit.owner
        lease = owner.get("lease")
        what = f"What: pid {root.pid} {redact(root.command())[:200]}, cwd {self.fs.cwd(root.pid)}"
        if unit.kind == "scope":
            count = len(unit.members)
            what += f", gate scope {unit.cgroup.rsplit('/', 1)[-1]} ({count} process{'es' if count != 1 else ''})"
        if lease:
            slot = f"{lease['pool']}-{lease['slot']}" if lease["slot"] else lease["pool"]
            age = f", started {minutes((now - lease['started']) / 60)} ago" if lease["started"] else ""
            what += f"; gate lease {slot} '{lease['name']}'{age}"
        what += f"; owner {owner.get('terminal') or 'none'} (via {owner['via']})."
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
        if unit.factor < 1:
            lines.append(f"Repeat offender: thresholds for '{unit.sig}' from {unit.who} are scaled by {unit.factor:g}.")
        return lines

    @staticmethod
    def rerun_hint() -> str:
        return ("Rerun: give it a memory cap (gate job --mem 10G NAME '<cmd>' where the gate supports --mem), split it "
                "into smaller batches, use fewer workers (jest --runInBand or --maxWorkers=2), or wait until "
                "`gate status` shows room.")

    def report_unit(self, unit: Unit, stage: int, now: float, proj: float) -> None:
        if stage == WARN:
            head = "memory is running out and this unit is growing (" + ("; ".join(self.host_reasons) or unit.growth) + ")"
        elif unit.leak:
            head = "this unit has grown steadily for an hour and is a suspected leak"
        else:
            head = f"this unit keeps growing ({unit.growth}) toward memory exhaustion"
        head = f"runaway-watch on {HOST}: {STAGE[stage]} - {head}."
        body = [head, *self.describe(unit, now, proj)]
        body.append("Nothing has been stopped. " + self.rerun_hint())
        text = "\n".join(body)
        self.deliver(unit, f"{STAGE[stage].lower()}:mem", text, text, coordinator_too=stage >= WARN, now=now)

    def report_unstoppable(self, unit: Unit, now: float) -> None:
        reasons = sorted({self.protected(self.procs[pid]) or "gone" for pid in unit.members if pid in self.procs})
        text = "\n".join([f"runaway-watch on {HOST}: STOP-level runaway, but nothing in it may be stopped "
                          f"({', '.join(reasons)}). Needs a person.", *self.describe(unit, now)])
        self.deliver(unit, "stop:unstoppable", text, text, coordinator_too=True, now=now)

    # ------------------------------------------------ memory stop

    def stop_targets(self, unit: Unit) -> list[P]:
        """The smallest stoppable piece: the whole gate scope, or the one process in the tree that grew most."""
        eligible = [self.procs[pid] for pid in unit.members if pid in self.procs and not self.protected(self.procs[pid])]
        if unit.kind == "scope" or not eligible:
            return eligible
        return [max(eligible, key=lambda p: (p.rss - unit.first_rss.get(p.pid, p.rss), p.rss))]

    def stop(self, unit: Unit, now: float, reasons: list[str]) -> None:
        targets = self.stop_targets(unit)
        enforced = self.enforce_signals
        signalled, dropped = [], []
        if enforced:
            for p in targets:
                fd = self.signaller.open_verified(p)
                if fd is None:
                    dropped.append(p.pid)
                    self.log("signal dropped: process exited or its pid now names another process", pid=p.pid)
                    continue
                if self.signaller.send(fd, signal.SIGTERM):
                    self.pending.append({"fd": fd, "pid": p.pid, "deadline": now + self.cfg["term_grace_s"]})
                    signalled.append(p.pid)
                else:
                    self.signaller.close(fd)
        count = 0
        if not unit.recorded:
            unit.recorded = True
            count = self.offenders.record(unit.who, unit.sig, now, "enforce" if enforced else "report-only")
        pids = " ".join(str(p.pid) for p in targets)
        if enforced:
            action = (f"Sent SIGTERM to pid {' '.join(map(str, signalled)) or '(none)'}; SIGKILL follows in "
                      f"{self.cfg['term_grace_s']:g} s if still running.")
            if dropped:
                action += f" Not signalled (exited or pid reused): {' '.join(map(str, dropped))}."
        else:
            action = (f"WOULD send SIGTERM to pid {pids}, then SIGKILL after {self.cfg['term_grace_s']:g} s. "
                      "Nothing was stopped: enforcement is off.")
        lines = [f"runaway-watch on {HOST}: STOP{self.mode(enforced)} - {'; '.join(reasons)}.", action,
                 *self.describe(unit, now)]
        if count >= self.cfg["repeat_count"]:
            lines.append(f"Repeat offender: '{unit.sig}' from {unit.who} reached STOP {count} times in "
                         f"{self.cfg['repeat_window_h']:g} h; its growth and size thresholds are scaled by "
                         f"{self.cfg['repeat_factor']:g} from now on.")
        lines.append(self.rerun_hint())
        text = "\n".join(lines)
        self.events.append({"t": now, "kind": "stop-action", "unit": unit.key, "targets": [p.pid for p in targets],
                            "enforced": enforced, "signalled": signalled, "repeat": count})
        self.deliver(unit, "stop:mem", text, text, coordinator_too=True, now=now)

    def reap_pending(self, now: float) -> None:
        keep = []
        for item in self.pending:
            if now < item["deadline"]:
                keep.append(item)
                continue
            if self.signaller.send(item["fd"], signal.SIGKILL):
                self.log("SIGKILL after grace period", pid=item["pid"])
            self.signaller.close(item["fd"])
        self.pending = keep

    # ------------------------------------------------ hold flag (R2)

    def hold_table(self) -> str:
        rows = sorted(self.units.values(), key=lambda u: u.size, reverse=True)[:10]
        lines = ["  size    GB/h   owner        pid      command"]
        for u in rows:
            rate = f"{u.slope * 3600 / GB:5.2f}" if u.growth else "    -"
            lines.append(f"  {u.size / GB:5.1f}  {rate}   {u.who[:12]:<12} {u.root.pid:<8} {redact(u.root.command())[:60]}")
        return "\n".join(lines)

    def update_hold(self, pressure: bool, now: float, runaways: list[Unit]) -> None:
        path = self.gate_state / HOLD_NAME
        if pressure:
            self.calm_since = None
            reason = "; ".join(self.host_reasons)[:200] or "host memory pressure"
            if not self.holding:
                self.holding = True
                if self.enforce_hold:
                    self.write_hold(path, reason, now)
                verb = "Holding" if self.enforce_hold else "WOULD hold"
                cause = ("A runaway is being handled separately." if runaways else
                         "No unit is a runaway right now, so nothing is being stopped.")
                text = (f"runaway-watch on {HOST}: {verb} new gate admissions{self.mode(self.enforce_hold)} - {reason}. "
                        f"{cause} The hold clears after {self.cfg['hold_clear_after_s']:g} s below the warning level, "
                        f"or by itself at expiry.\nUnits by size:\n{self.hold_table()}")
                self.events.append({"t": now, "kind": "hold", "enforced": self.enforce_hold, "text": text})
                self.log("hold", enforced=self.enforce_hold, reason=reason)
                if self.cfg["coordinator"]:
                    self.messenger.send(self.cfg["coordinator"], text)
            elif self.enforce_hold and now - self.hold_written >= 60:
                self.write_hold(path, reason, now)
        elif self.holding:
            self.calm_since = self.calm_since if self.calm_since is not None else now
            if now - self.calm_since >= self.cfg["hold_clear_after_s"]:
                self.holding = False
                self.clear_hold(path)
                self.events.append({"t": now, "kind": "hold-cleared", "enforced": self.enforce_hold})
                self.log("hold cleared", enforced=self.enforce_hold)
                if self.cfg["coordinator"]:
                    self.messenger.send(self.cfg["coordinator"], f"runaway-watch on {HOST}: memory pressure eased; "
                                        f"{'hold cleared' if self.enforce_hold else 'the hold WOULD clear now'}.")

    def write_hold(self, path: Path, reason: str, now: float) -> None:
        try:
            write_json_atomic(path, {"reason": reason, "until": now + self.cfg["hold_ttl_s"], "set_by": "runaway-watch",
                                     "set_at": now, "host": HOST})
            self.hold_written = now
        except OSError as exc:
            self.log("could not write the hold flag", error=str(exc))

    def clear_hold(self, path: Path) -> None:
        if not self.enforce_hold:
            return
        try:
            if json.loads(path.read_text()).get("set_by") == "runaway-watch":
                path.unlink()
        except (OSError, ValueError, AttributeError):
            pass

    # ------------------------------------------------ disk (SIGSTOP the writer, R5)

    def evaluate_disk(self, now: float) -> None:
        c, host = self.cfg, self.host
        writers = [u for u in self.units.values() if u.write_rate >= c["disk_writer_min_mb_s"] * 2 ** 20]
        if not writers:
            return
        writer = max(writers, key=lambda u: u.write_rate)
        result = fit(self.disk_hist, now, c["sustained_window_min"] * 60)
        loss = -result[0] if result and result[0] < 0 else 0.0
        proj = host.disk_free / loss / 60 if loss else INF
        if host.disk_free < c["stop_disk_free_gb"] * GB:
            if not any(item["unit"] == writer.key for item in self.paused):
                self.pause(writer, now)
        elif proj < c["notice_projection_min"]:
            stage = WARN if proj < c["warn_projection_min"] else NOTICE
            text = "\n".join([f"runaway-watch on {HOST}: {STAGE[stage]} - disk {c['disk_path']} has {gb(host.disk_free)} "
                              f"free and is filling at {loss * 3600 / GB:.1f} GB/h (full in {minutes(proj)}); this unit "
                              f"writes the most ({writer.write_rate / 2 ** 20:.0f} MB/s).", *self.describe(writer, now),
                              self.directories(writer), "Nothing has been paused."])
            self.deliver(writer, f"{STAGE[stage].lower()}:disk", text, text, coordinator_too=stage >= WARN, now=now)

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

    def pause_targets(self, unit: Unit) -> list[P]:
        eligible = [self.procs[pid] for pid in unit.members if pid in self.procs and not self.protected(self.procs[pid])]
        if unit.kind == "scope":
            return eligible
        writing = sorted((p for p in eligible if unit.writes.get(p.pid)), key=lambda p: -unit.writes[p.pid])
        return writing[:1] or eligible[:1]

    def postgres_link(self, targets: list[P]) -> str | None:
        """Why pausing these could freeze postgres (R5), or None. Fails closed: unsure means a reason."""
        ports = set(self.cfg["postgres_ports"])
        try:
            unix_paths, peers = None, None
            for p in targets:
                if p.names() & {"postgres", "postmaster"}:
                    return f"pid {p.pid} is postgres"
                inodes = self.fs.socket_inodes(p.pid)
                if not inodes:
                    continue
                if inodes & self.fs.tcp_inodes(p.pid, ports):
                    return f"pid {p.pid} has a TCP connection on port {'/'.join(map(str, sorted(ports)))}"
                if unix_paths is None:
                    unix_paths = self.fs.unix_paths()
                if not any(".s.PGSQL." in path for path in unix_paths.values()):
                    continue
                for inode in inodes:
                    path = unix_paths.get(inode)
                    if path is None:
                        continue
                    if ".s.PGSQL." in path:
                        return f"pid {p.pid} holds the postgres socket {path}"
                    if path == "":
                        if peers is None:
                            peers = self.fs.unix_peers()
                        if ".s.PGSQL." in unix_paths.get(peers.get(inode, -1), ""):
                            return f"pid {p.pid} is connected to postgres through {unix_paths[peers[inode]]}"
        except Exception as exc:
            return f"could not rule out a postgres connection ({type(exc).__name__})"
        return None

    def pause(self, unit: Unit, now: float) -> None:
        c = self.cfg
        targets = self.pause_targets(unit)
        head = (f"runaway-watch on {HOST}: disk {c['disk_path']} has {gb(self.host.disk_free)} free (under "
                f"{c['stop_disk_free_gb']:g} GB) and this unit is writing {unit.write_rate / 2 ** 20:.0f} MB/s.")
        why_not = "nothing in it may be paused" if not targets else self.postgres_link(targets)
        if why_not:
            text = "\n".join([head, f"Not paused: {why_not}. Free space by hand; the watchdog never deletes files.",
                              *self.describe(unit, now), self.directories(unit)])
            self.events.append({"t": now, "kind": "pause-refused", "unit": unit.key, "why": why_not})
            self.deliver(unit, "stop:disk-refused", text, text, coordinator_too=True, now=now)
            return
        enforced = self.enforce_signals
        paused = []
        if enforced:
            for p in targets:
                fd = self.signaller.open_verified(p)
                if fd is None:
                    continue
                if self.signaller.send(fd, signal.SIGSTOP):
                    self.paused.append({"fd": fd, "pid": p.pid, "start": p.start, "cmdline": list(p.cmdline),
                                        "unit": unit.key, "terminal": unit.who})
                    paused.append(p.pid)
                else:
                    self.signaller.close(fd)
            self.save_paused()
        pids = " ".join(str(p.pid) for p in targets)
        verb = f"Paused pid {' '.join(map(str, paused))} (SIGSTOP)" if enforced else f"WOULD pause pid {pids} (SIGSTOP)"
        resume = (f"Resume by hand: kill -CONT {pids}. The watchdog {'resumes' if enforced else 'would resume'} it by "
                  f"itself once {c['disk_path']} has more than {c['resume_disk_free_gb']:g} GB free. Nothing is lost "
                  "while paused and no file is deleted.")
        text = "\n".join([head, verb + self.mode(enforced) + ".", resume, *self.describe(unit, now), self.directories(unit)])
        self.events.append({"t": now, "kind": "pause-action", "unit": unit.key, "targets": [p.pid for p in targets],
                            "enforced": enforced})
        if not enforced:
            self.paused.append({"fd": None, "pid": None, "unit": unit.key, "would": True})
        self.deliver(unit, "stop:disk", text, text, coordinator_too=True, now=now)

    def resume_paused(self, now: float) -> None:
        if not self.paused or self.host.disk_free < self.cfg["resume_disk_free_gb"] * GB:
            return
        for item in self.paused:
            if item.get("fd") is not None:
                self.signaller.send(item["fd"], signal.SIGCONT)
                self.signaller.close(item["fd"])
                self.log("resumed after disk space returned", pid=item["pid"])
                if self.cfg["coordinator"] or item.get("terminal"):
                    who = item.get("terminal") if item.get("terminal") != "unowned" else self.cfg["coordinator"]
                    if who:
                        self.messenger.send(who, f"runaway-watch on {HOST}: disk space is back; resumed pid {item['pid']} (SIGCONT).")
            self.events.append({"t": now, "kind": "resume", "unit": item["unit"], "enforced": item.get("fd") is not None})
        self.paused = []
        self.save_paused()

    def check_paused_by_hand(self) -> None:
        """An owner who ran kill -CONT took it back; stop tracking it."""
        keep = []
        for item in self.paused:
            p = self.procs.get(item["pid"]) if item.get("pid") else None
            if item.get("fd") is not None and (p is None or p.start != item["start"] or p.state not in ("T", "t")):
                self.signaller.close(item["fd"])
                continue
            keep.append(item)
        if len(keep) != len(self.paused):
            self.paused = keep
            self.save_paused()

    def save_paused(self) -> None:
        rows = [{k: item[k] for k in ("pid", "start", "cmdline", "unit", "terminal")} for item in self.paused
                if item.get("fd") is not None]
        try:
            write_json_atomic(self.own_state / "paused.json", rows)
        except OSError:
            pass

    def adopt_paused(self) -> None:
        """After a restart, keep resuming what this watchdog paused, if each pid is still that process."""
        try:
            rows = json.loads((self.own_state / "paused.json").read_text())
        except (OSError, ValueError):
            return
        for row in rows if isinstance(rows, list) else []:
            try:
                observed = P(pid=int(row["pid"]), start=int(row["start"]), cmdline=tuple(row["cmdline"]))
            except (KeyError, TypeError, ValueError):
                continue
            fd = self.signaller.open_verified(observed) if self.signaller.available() else None
            if fd is not None:
                self.paused.append({"fd": fd, "pid": observed.pid, "start": observed.start, "cmdline": row["cmdline"],
                                    "unit": str(row.get("unit", "")), "terminal": str(row.get("terminal", ""))})

    # ------------------------------------------------ logs, du, shutdown

    def log_tail(self, unit: Unit):
        """A callable for the sender thread: last lines of the gate job's log, redacted. Owner messages only."""
        lease = unit.owner.get("lease")
        lines = self.cfg["log_tail_lines"]
        if not lease or lease["pool"] != "job" or not JOB_NAME.fullmatch(lease["name"]) or not lines:
            return None
        name, jobs = lease["name"], self.gate_state / "jobs"

        def tail() -> list[str]:
            path = jobs / f"{name}.log"
            if path.is_file():
                with open(path, "rb") as stream:
                    stream.seek(max(0, path.stat().st_size - 64 * 1024))
                    text = stream.read().decode("utf-8", "replace").splitlines()[-lines:]
            else:
                result = subprocess.run(["journalctl", "--user", "-u", f"gate-job-{name}", "-n", str(lines),
                                         "--no-pager", "-o", "cat"], capture_output=True, text=True, timeout=5)
                text = result.stdout.splitlines()[-lines:]
            return [redact(line)[:300] for line in text]

        return tail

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
        if self.paused and self.host and self.host.disk_free >= self.cfg["stop_disk_free_gb"] * GB:
            self.resume_paused_now()
        for item in self.paused:
            if item.get("fd") is not None:
                self.signaller.close(item["fd"])

    def resume_paused_now(self) -> None:
        for item in self.paused:
            if item.get("fd") is not None:
                self.signaller.send(item["fd"], signal.SIGCONT)
                self.signaller.close(item["fd"])
        self.paused = []
        self.save_paused()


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


def make_watchdog(cfg: dict) -> Watchdog:
    fs = ProcFS() if LINUX else MacFS()
    return Watchdog(cfg, fs, Messenger(cfg["hc_command"], stderr_log), Signaller(fs), stderr_log)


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
    watchdog = make_watchdog({**cfg, "enforce_signals": False, "enforce_hold": False})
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

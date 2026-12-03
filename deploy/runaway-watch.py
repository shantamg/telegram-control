#!/usr/bin/env python3
"""Watch a Linux bot for runaway memory and disk growth, attribute it to the agent that started the work, and
log what it sees. Observe-only: the one output is a JSON object per line on stdout (journald under systemd).
It never signals, pauses, writes a file, starts a process or sends a message.

runaway-watch run [--config PATH]       the observer (systemd: deploy/runaway-watch@.service)
runaway-watch once [--config PATH]      one scan: print the host and the largest units as JSON lines
runaway-watch check-config [PATH]       validate a config file and print the settings that would apply

Thresholds, stages and the reasoning behind them are in docs/runaway-watch.md. Inputs are /proc,
/sys/fs/cgroup, the gate's lease files (read only) and this program's own config. Nothing read from agents or
leases is acted on, and none of it is logged as is: a command as a summary without argument values, a path as
its last component, a lease's names only when they are shaped like the gate's.
"""
from __future__ import annotations

import argparse
import collections
import fnmatch
import gc
import json
import math
import os
import re
import signal
import socket
import stat as statmod
import sys
import time
from pathlib import Path

LINUX = sys.platform.startswith("linux")
HOST = socket.gethostname().split(".")[0]
GB = 1024 ** 3
MB = 1024 ** 2
HOME = Path.home()
XDG_STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
DEFAULT_CONFIG = Path("/etc/runaway-watch/config.json")
TERMINAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,63}")
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}")
SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
NOTICE, WARN, STOP = 1, 2, 3
INF = float("inf")
CLK_TCK = os.sysconf("SC_CLK_TCK")
CONFIG_MAX_BYTES = 64 * 1024
LEASE_MAX_BYTES = 16 * 1024
CMDLINE_MAX_BYTES = 4096  # of a command line; the rest is never read
LINE_MAX_BYTES = 4096  # one log line, far under journald's LineMax (48K)
HELD = "would-stop-held"  # a would-stop held by its hourly cap, named by unit and pid only
# The cap each event counts against; any other event counts against max_events_per_hour.
CAP_OF = {"would-stop": "max_urgent_events_per_hour", "host-critical": "max_urgent_events_per_hour",
          HELD: "max_would_stop_held_per_hour"}
URGENT = {"would-stop", "host-critical"}  # the first of each in an hour is logged even over the cap
WOULD_STOP_PER_TICK = 5
HELD_NAMED = 20  # held would-stops named by unit and pid in the next logged event

# ---------------------------------------------------------------- config

# name: (default, type, low, high). Lists hold strings; bounds apply to their length.
SCHEMA: dict[str, tuple] = {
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
    "stop_disk_free_gb": (3, float, 0.5, 1000),
    "disk_writer_min_mb_s": (2, float, 0.1, 10000),
    "event_repeat_min": (30, float, 1, 1440),        # the same event for the same unit at most this often
    "max_events_per_hour": (60, int, 1, 3600),      # and at most this many events in any hour
    "max_urgent_events_per_hour": (10, int, 2, 600),  # and this many would-stop and host-critical
    "max_would_stop_held_per_hour": (6, int, 1, 12),  # and this many would-stop-held
    "protected": ([], list, 0, 100),
    "agent_names": (["claude", "codex"], list, 1, 20),
}
DEFAULTS = {key: spec[0] for key, spec in SCHEMA.items()}
# Never a would-stop target, whatever the config says. Matched against the command name and argv[0]/argv[1].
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
        if kind in (int, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind is int and not isinstance(value, int)):
                problems.append(f"{key} must be a number")
            elif not math.isfinite(value) or not (low <= value <= high):
                problems.append(f"{key}={value} is outside {low}..{high}")
        elif kind is str:
            if not isinstance(value, str) or not (low <= len(value) <= high) or "\0" in value:
                problems.append(f"{key} must be a string of {low}..{high} characters")
        elif kind is list:
            if not isinstance(value, list) or not (low <= len(value) <= high) or not all(isinstance(v, str) for v in value):
                problems.append(f"{key} must be a list of {low}..{high} strings")
            elif not all(0 < len(v) <= 200 for v in value):
                problems.append(f"{key} entries must be 1..200 characters")
    if not problems:
        merged = {**DEFAULTS, **raw}
        if merged["light_tick_s"] > merged["full_tick_s"]:
            problems.append("light_tick_s must not exceed full_tick_s")
        if merged["warn_projection_min"] > merged["notice_projection_min"]:
            problems.append("warn_projection_min must not exceed notice_projection_min")
    return problems


def load_config(path: Path) -> tuple[dict, list[str]]:
    """The settings to run with and what was wrong. Any problem means the built-in defaults.

    One descriptor, opened without following a symlink, is checked (regular file, owner, mode, size) and then
    read, so the file checked is the file parsed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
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
            data = os.read(fd, CONFIG_MAX_BYTES + 1)
            if len(data) > CONFIG_MAX_BYTES:
                problems.append(f"{path} is larger than {CONFIG_MAX_BYTES} bytes")
            else:
                try:
                    raw = json.loads(data)
                except (ValueError, RecursionError) as exc:  # RecursionError: nesting deeper than the parser allows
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


def read_state_json(path: Path, limit: int):
    """JSON from at most `limit` bytes of a regular file, opened without following a symlink or blocking (a FIFO
    or device is refused, not waited on). None for anything else: missing, oversized, odd or malformed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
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
    if len(data) > limit:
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

NAME = re.compile(r"[A-Za-z0-9_.+-]{1,64}")  # a program, script, module or subcommand that may be logged
LONG_OPTION = re.compile(r"--[A-Za-z0-9][A-Za-z0-9_.-]{0,30}")
SUMMARY_OPTIONS = 8
INTERPRETERS = {"python", "node", "bun", "deno", "ruby", "perl"}
DASH_CODE = {"python", "node", "ruby", "perl"}  # take the argument after a code option as the code, even "-x"
RUN_VERBS = ("run", "run-script", "exec", "dlx", "x", "task")
# Programs whose script, module or subcommand is named in a summary, by family: single-letter options known to take
# no value, letters whose option is followed by inline code, letters followed by a module name, and the verbs
# after which the next argument is named too. Any other option may take the next argument as its value, so
# after one nothing more is named.
LAUNCHERS = {
    "python": ("bBdEhiIOPqsSuvVx", "c", "m", ()),
    "node": ("", "ep", "", ()),
    "bun": ("", "e", "", RUN_VERBS),
    "deno": ("", "", "", RUN_VERBS),
    "ruby": ("", "e", "", ()),
    "perl": ("", "eE", "", ()),
    "sh": ("abefhiklmnprtuvxBCDEHPT", "c", "", ()),
    "npx": ("", "c", "", ()),
    "npm": ("", "c", "", RUN_VERBS),
    "uv": ("", "", "", ("run",)),
}
FAMILY = {"bash": "sh", "zsh": "sh", "dash": "sh", "ksh": "sh", "bunx": "npx", "pnpx": "npx", "uvx": "npx",
          "pnpm": "npm", "yarn": "npm", "poetry": "uv", "pipx": "uv"}
LONG_CODE = {"--eval", "--print", "--call", "--command"}
CLUSTER_LETTERS = 4  # of a short-option cluster that may be shown
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_.,:/@%+-]*")  # a plain, unquoted shell assignment
COMMAND_WORD = re.compile(r"[A-Za-z0-9_.+/-]+")  # a shell word that can only be a program's name or path
STDIN_SCRIPT = {"sh": "s"}  # a letter after which the script comes from stdin and every argument is the script's


def family(program: str) -> str:
    """python3.11 -> python, bash -> sh."""
    stem = program.rstrip("0123456789.")
    return FAMILY.get(stem, stem)


def name_of(path: str) -> str | None:
    """The last component of a path, if it is a plain name of at most 64 characters."""
    base = path.rpartition("/")[2]
    return base if NAME.fullmatch(base) else None


def last_part(path: str) -> str:
    """The last component of a path, at most 64 characters; "/" for the root."""
    return path.rstrip("/").rpartition("/")[2][:64] or "/"


def gate_scope(cgroup: str) -> bool:
    """A *.scope or *.service directly under gate.slice or gate-background.slice."""
    parent, _, leaf = cgroup.rpartition("/")
    stem, _, kind = leaf.rpartition(".")
    return parent.endswith(("/gate.slice", "/gate-background.slice")) and bool(stem) and kind in ("scope", "service")


def first_command(code: str) -> str | None:
    """The program a shell string runs: its first word after plain VAR=value assignments, if that word is only a
    name or path. None at any other word: a quote, expansion or escape can hide a space, so the next word may
    still be a value, and a redirection, `;`, `~`, `?` or `=` makes the word's last part a value."""
    for word in code.split(None, 8)[:8]:
        if not ASSIGNMENT.fullmatch(word):
            return name_of(word) if COMMAND_WORD.fullmatch(word) else None
    return None


def summarize(argv, comm: str) -> str:
    """`program [script, module or subcommand] [option names] (+N args)`, never an argument's value: `--foo=bar`
    is `--foo`, `-pSECRET` is `-p`, and every other argument is only counted. One pass over the argv.

    A launcher's flag, code and module letters apply only until its first non-option argument; after that a short
    option shows only its first letter. A cluster that contains a code or module letter anywhere is that option.
    A pending code or module argument stays pending past flags, `--`, long options and unknown options, and after
    anything but known flags it is hidden even from a shell's first-command naming. For DASH_CODE interpreters
    the argument after a code option is the code whatever it starts with. A shell's `-s` (in any cluster) names
    nothing more. A runner names at most one verb and the argument after it."""
    program = name_of((argv[0].split(None, 1) or [""])[0]) or name_of(comm) or "?"
    kin = family(program)
    spec = LAUNCHERS.get(kin)
    flags, code, module, verbs = spec or ("", "", "", ())
    words, hidden, options = [program], 0, 0
    slots = 1 if spec else 0  # arguments that may still be named
    expect = None  # what the next non-option argument is: "code", "module" or an option's "value"
    dashdash = started = False
    for arg in argv[1:]:
        pending = expect in ("code", "module")
        if expect == "code" and kin in DASH_CODE:
            hidden += 1
            expect, slots, started = None, 0, True
            continue
        if arg.startswith("-") and len(arg) > 1 and not dashdash:
            if arg == "--":
                dashdash = True
                if pending:
                    slots = 0
                else:
                    expect = None
                continue
            if arg.startswith("--"):
                name, eq, _ = arg.partition("=")
                shown = name if LONG_OPTION.fullmatch(name) else None
                if pending:
                    slots = 0
                else:
                    expect = None if eq else "code" if name in LONG_CODE else "value"
                    if eq and name in LONG_CODE:
                        slots, started = 0, True
            else:
                letters = arg[1:]
                if any(ch in letters for ch in STDIN_SCRIPT.get(kin, "")):
                    slots = 0
                i, at = 0, None
                if not started:
                    while i < len(letters) and letters[i] in flags:
                        i += 1
                    at = next((k for k, ch in enumerate(letters) if ch in code or ch in module), None)
                head = letters[:min(i + 1, CLUSTER_LETTERS)]
                shown = "-" + head if head[-1].isascii() and head[-1].isalnum() else None
                if at is not None:
                    kind = "code" if letters[at] in code else "module"
                    if at + 1 < len(letters):
                        expect, slots, started = None, 0, True
                    else:
                        expect = kind
                elif pending:
                    if i < len(letters):
                        slots = 0
                elif i < len(letters):
                    expect = None if i + 1 < len(letters) else "value"
                else:
                    expect = None
            if shown and options < SUMMARY_OPTIONS:
                words.append(shown)
                options += 1
            else:
                hidden += 1
            continue
        if expect == "code":
            command = first_command(arg) if slots and kin == "sh" else None
            if command:
                words.append(command)
            hidden += 1
            slots = 0
        elif slots and expect in (None, "module"):
            named = name_of(arg)
            if named:
                words.append(named)
            else:
                hidden += 1
            slots = 1 if expect is None and named in verbs else 0
            verbs = ()
        else:
            hidden += 1
            slots = 0
        expect, started = None, True
    return " ".join(words) + (f" (+{hidden} arg{'s' if hidden != 1 else ''})" if hidden else "")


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
            if len(self.cmdline) > 1 and family(os.path.basename(self.cmdline[0])) in INTERPRETERS:
                names.add(os.path.basename(self.cmdline[1]))
        names.discard("")
        return names

    def command(self) -> str:
        """A summary of the command line (see summarize), built only when an event is logged."""
        if self.cmdline:
            return summarize(self.cmdline, self.comm or "")
        return f"[{self.comm if NAME.fullmatch(self.comm or '') else '?'}]"


class Host:
    __slots__ = ("total", "available", "swap_free", "headroom", "mem_full10", "mem_full60", "io_full60",
                 "disk_free", "disk_total")

    def __init__(self, **fields):
        for name in self.__slots__:
            setattr(self, name, fields.get(name))


class ProcFS:
    """Reads /proc and /sys/fs/cgroup, or a fake tree under other roots (tests)."""

    def __init__(self, proc: str | Path = "/proc", cgroup: str | Path = "/sys/fs/cgroup"):
        self.proc, self.cgroot = Path(proc), Path(cgroup)
        self.statvfs = os.statvfs
        self.cache: dict[tuple, tuple] = {}
        self._boot: float | None = None

    def _text(self, *parts, limit: int = 1 << 20) -> str:
        with open(self.proc.joinpath(*map(str, parts)), "rb") as stream:
            return stream.read(limit).decode("utf-8", "replace")

    def meminfo(self) -> dict[str, int]:
        info = {}
        for line in self._text("meminfo").splitlines():
            key, _, value = line.partition(":")
            fields = value.split()
            if fields:
                info[key] = int(fields[0]) * (1024 if fields[1:2] == ["kB"] else 1)
        return info

    def psi(self, kind: str) -> dict:
        try:
            text = self._text("pressure", kind)
        except OSError:
            return {}
        out = {}
        for line in text.splitlines():
            head, *pairs = line.split()
            out[head] = {k: float(v) for k, v in (pair.split("=", 1) for pair in pairs)}
        return out

    def host(self, disk_path: str) -> Host:
        info = self.meminfo()
        mem, io = self.psi("memory"), self.psi("io")
        disk = self.statvfs(disk_path)
        available, swap = info.get("MemAvailable", 0), info.get("SwapFree", 0)
        return Host(total=info["MemTotal"], available=available, swap_free=swap, headroom=available + swap,
                    mem_full10=mem.get("full", {}).get("avg10"), mem_full60=mem.get("full", {}).get("avg60"),
                    io_full60=io.get("full", {}).get("avg60"), disk_free=disk.f_bavail * disk.f_frsize,
                    disk_total=disk.f_blocks * disk.f_frsize)

    def stat(self, pid: int) -> tuple[str, str, int, int, int]:
        """(comm, state, ppid, utime+stime, start time in ticks since boot: field 22)."""
        data = self._text(pid, "stat")
        right = data.rfind(")")
        rest = data[right + 2:].split()
        return data[data.find("(") + 1:right], rest[0], int(rest[1]), int(rest[11]) + int(rest[12]), int(rest[19])

    def cmdline(self, pid: int) -> tuple[str, ...]:
        return tuple(part for part in self._text(pid, "cmdline", limit=CMDLINE_MAX_BYTES).split("\0") if part)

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
            return terminal_from_environ(stream.read(1 << 20))

    def bytes_written(self, pid: int) -> int | None:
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
        for name in os.listdir(base)[:1000]:
            try:
                targets.append(os.readlink(base / name))
            except OSError:
                continue
        return targets

    def boot_time(self) -> float:
        if self._boot is None:
            self._boot = 0.0
            for line in self._text("stat").splitlines():
                if line.startswith("btime "):
                    self._boot = float(line.split()[1])
        return self._boot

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
                           cmdline=cmdline, cgroup=cgroup, terminal=terminal, wbytes=self.bytes_written(pid))
        for key in [k for k in self.cache if k not in seen]:
            del self.cache[key]
        return procs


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


def rounded(value: float, places: int = 2):
    return round(value, places) if math.isfinite(value) else None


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


def unit_name(unit: Unit) -> str:
    """What a unit is logged as: a gate scope's systemd name (run-r<hex>.scope), or tree:<pid>:<start>."""
    return unit.cgroup.rpartition("/")[2] if unit.kind == "scope" else unit.key


# ---------------------------------------------------------------- the observer

class Observer:
    def __init__(self, cfg: dict, fs, emit, gate_state: Path | None = None, pid: int | None = None, history: int = 0):
        self.cfg, self.fs, self.emit = cfg, fs, emit
        self.gate_state = gate_state or XDG_STATE / "resource-gate"
        self.pid = pid or os.getpid()
        self.uid = os.getuid()
        self.protected_patterns = BUILTIN_PROTECTED + list(cfg["protected"])
        self.agent_names = set(cfg["agent_names"])
        self.units: dict[str, Unit] = {}
        self.procs: dict[int, P] = {}
        self.host: Host | None = None
        self.host_level = 0
        self.host_reasons: list[str] = []
        self.table_at: float | None = None
        self.last_full: float | None = None
        self.first_scan_at: float | None = None
        longest = max(cfg["leak_window_min"], cfg["sustained_window_min"], cfg["fast_window_min"]) * 60
        self.samples = int(longest / cfg["full_tick_s"]) + 10
        self.disk_hist: collections.deque = collections.deque(maxlen=self.samples)
        self.prev_writes: dict[tuple, int] = {}
        self.write_interval: float | None = None
        self.proc_hist: dict[tuple, collections.deque] = {}
        self.disk_assessed: tuple | None = None
        self.psi_high_since: float | None = None
        self.sent: dict[tuple, float] = {}
        self.windows = {key: collections.deque() for key in ("max_events_per_hour", *CAP_OF.values())}  # (t, event)
        self.suppressed: dict[str, set] = {}  # event kind -> scopes held back by a cap
        self.held_names: dict[str, dict] = {}  # scope -> {unit, pid} of a held would-stop, until the next event
        self.disk_logged: set[str] = set()  # disk levels already logged in the current low-disk episode
        self.events: collections.deque = collections.deque(maxlen=history)  # tests only; 0 keeps nothing

    # ------------------------------------------------ logging (the only output)

    def report(self, now: float, event: str, scope: str, build, held: bool = False, name: dict | None = None) -> bool:
        """Log one event: the same event for the same scope (a unit, the host or the disk) at most once every
        event_repeat_min, and at most as many an hour as its cap in CAP_OF allows. The first would-stop and the
        first host-critical in an hour are logged even over theirs.
        An event over its cap, or `held` by its caller, is counted in the next logged event's suppressed_events, and
        its `name` (a would-stop's unit, pid, rank and of, never a command) listed by unit and pid in
        suppressed_would_stops. A would-stop over its cap is also logged at once as a would-stop-held line of
        just that name, under the same dedup and its own cap. That line neither carries nor clears the counts.
        `build` makes the fields only when the event is actually logged, so nothing is read or summarized for an
        event that is not; if it fails, nothing is recorded as sent."""
        key = (scope, event)
        last = self.sent.get(key)
        if last is not None and now - last < self.cfg["event_repeat_min"] * 60:
            return False
        cap = CAP_OF.get(event, "max_events_per_hour")
        window = self.windows[cap]
        while window and window[0][0] <= now - 3600:
            window.popleft()
        capped = len(window) >= self.cfg[cap] and not (event in URGENT and all(kind != event for _, kind in window))
        if held or capped:
            self.suppressed.setdefault(event, set()).add(scope)
            if name is not None:
                if len(self.held_names) < HELD_NAMED:
                    self.held_names.setdefault(scope, {"unit": name["unit"], "pid": name["pid"]})
                if capped:
                    self.report(now, HELD, scope, lambda: name)
            return False
        record = {"t": round(now, 1), "event": event, "host": HOST, **build()}
        self.sent[key] = now
        window.append((now, event))
        if self.suppressed and event != HELD:  # distinct events held back since the last logged event, by kind
            record["suppressed_events"] = {kind: len(scopes) for kind, scopes in sorted(self.suppressed.items())}
            self.suppressed.clear()
            self.held_names.pop(scope, None)
            if self.held_names:
                record["suppressed_would_stops"] = list(self.held_names.values())
            self.held_names.clear()
        self.events.append(record)
        self.emit(record)
        return True

    def failed(self, now: float, exc: BaseException, during: str) -> None:
        """Log an exception as tick-failed, once per error type every event_repeat_min, and carry on. Only its
        type, the event it broke and where in this file it happened are logged, never its message: a message can
        quote anything the observer read."""
        error = type(exc).__name__
        self.report(now, "tick-failed", "host:" + error,
                    lambda: {"error": error, "during": during, "where": raised_at(exc)})

    def report_safely(self, now: float, event: str, scope: str, build, held: bool = False, name: dict | None = None) -> bool:
        """report(), with a failure to build one event logged as tick-failed instead of ending the tick, so the
        remaining units, the host, disk and would-stop events are still evaluated."""
        try:
            return self.report(now, event, scope, build, held, name)
        except Exception as exc:
            self.failed(now, exc, event)
            return False

    # ------------------------------------------------ host signals, every light tick

    def light_tick(self, now: float) -> None:
        self.host = self.fs.host(self.cfg["disk_path"])
        full10 = self.host.mem_full10
        if full10 is not None and full10 > self.cfg["stop_psi_full_avg10"]:
            self.psi_high_since = self.psi_high_since if self.psi_high_since is not None else now
        else:
            self.psi_high_since = None

    # ------------------------------------------------ unit table, every full tick

    def full_tick(self, now: float) -> None:
        if self.host is None:
            self.light_tick(now)
        self.disk_hist.append((now, self.host.disk_free))
        full10 = self.host.mem_full10
        if (full10 is not None and full10 >= self.cfg["thrash_skip_psi_full_avg10"] and self.table_at is not None
                and now - self.table_at < self.cfg["max_cached_table_s"]):
            self.report_safely(now, "scan-skipped", "host", lambda: {"psi_mem_full_avg10": full10,
                        "detail": "memory thrashing: evaluating the cached unit table"})
            return
        self.procs = self.fs.scan()
        if self.first_scan_at is None:
            self.first_scan_at = now
        self.build_units(now)
        self.table_at = now
        self.last_full = now

    def is_agent(self, p: P) -> bool:
        if not p.cmdline:
            return p.comm in self.agent_names
        first = os.path.basename(p.cmdline[0])
        if first in self.agent_names or p.comm in self.agent_names:
            return True
        if family(first) in INTERPRETERS and len(p.cmdline) > 1:
            script = p.cmdline[1]
            return (os.path.basename(script) in self.agent_names or "/@anthropic-ai/claude-code/" in script
                    or "/@openai/codex/" in script)
        return False

    def protected(self, p: P) -> str | None:
        """Why this process would never be a stop target, or None."""
        if p.pid <= 2 or p.pid == self.pid:
            return "init or the observer itself"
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
            return "gate or observer"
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
        for path in paths[:500]:
            if path.name.startswith("wait-"):
                continue
            raw = read_state_json(path, LEASE_MAX_BYTES)
            if not isinstance(raw, dict) or str(raw.get("pool", "")).startswith("wait:"):
                continue
            pid, started = raw.get("pid"), epoch(raw.get("started"))
            if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid < 2 ** 22 or started is None:
                continue  # a lease without a sane pid and start time is skipped
            terminal, pool, name = (str(raw.get(key) or "") for key in ("terminal", "pool", "name"))
            slot = raw.get("slot")
            leases[pid] = {
                "pool": pool if NAME.fullmatch(pool) else None,
                "slot": slot if isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot < 1000 else None,
                "pid": pid, "terminal": terminal if TERMINAL.fullmatch(terminal) else "",
                "name": name if JOB_NAME.fullmatch(name) else None, "started": started,
            }
        return leases

    def started_at(self, p: P) -> float | None:
        boot = self.fs.boot_time()
        return boot + p.start / CLK_TCK if boot and p.start is not None else None

    def lease_trusted(self, lease: dict, holder: P) -> bool:
        """The holder pid must be the process that wrote the lease: started this boot, and no later than 1 s after
        the lease's time (clock-tick rounding). Unverifiable means untrusted."""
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
        """Owner of a process: 1 gate scope -> lease, 2 its own HC_TERMINAL_ID, 3 nearest agent ancestor's, 4 unowned.
        No command text is built here: labels are made only when an event is logged."""
        p = self.procs[pid]
        lease = self.lease_for(pid, leases) if gate_scope(p.cgroup or "") else None
        if lease and lease["terminal"]:
            return {"terminal": lease["terminal"], "via": "gate lease", "lease": lease}
        extra = {"lease": lease} if lease else {}
        if p.terminal:
            return {"terminal": p.terminal, "via": "its environment", **extra}
        cur, steps = self.procs.get(p.ppid), 0
        while cur and cur.pid > 1 and steps < 64:
            if self.is_agent(cur):
                return {"terminal": cur.terminal, "via": f"agent ancestor {name_of(cur.comm) or '?'} pid {cur.pid}", **extra}
            cur, steps = self.procs.get(cur.ppid), steps + 1
        return {"terminal": "", "via": f"unowned (uid {p.uid})", **extra}

    def build_units(self, now: float) -> None:
        leases = self.read_leases()
        groups: dict[str, tuple[str, str, list[int]]] = {}
        for p in self.procs.values():
            if p.pid <= 2 or p.pid == self.pid or (not p.cmdline and not p.rss):
                continue
            if gate_scope(p.cgroup or ""):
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
                if now == self.first_scan_at:  # already running when the observer started: not in startup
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
        for unit in units.values():
            self.classify_growth(unit, now, self.host.total)

    def track_processes(self, now: float) -> None:
        """RSS history per process *in its unit*: keyed by pid, start time and unit, for processes big enough to
        explain a unit's growth. A history is dropped the first scan its key is missing, so a process that changes
        unit (or leaves and comes back) starts from a new baseline."""
        seen = set()
        for unit in self.units.values():
            for pid in unit.members:
                p = self.procs[pid]
                key = (p.pid, p.start, unit.key)
                hist = self.proc_hist.get(key)
                if hist is None:
                    if p.rss < 32 * MB:
                        continue
                    hist = self.proc_hist[key] = collections.deque(maxlen=self.samples)
                hist.append((now, p.rss))
                seen.add(key)
        for key in [k for k in self.proc_hist if k not in seen]:
            del self.proc_hist[key]

    def process_growth(self, p: P, unit: Unit, window: float) -> int:
        """How much this process grew inside `unit` over the `window` seconds up to its latest sample."""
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

    # ------------------------------------------------ deciding, every light tick

    def evaluate(self, now: float) -> None:
        c, host = self.cfg, self.host
        if host is None or not self.units:
            return
        ram, headroom = host.total, host.headroom
        horizon = now - self.cfg["event_repeat_min"] * 60
        for key in [k for k, t in self.sent.items() if t <= horizon]:
            del self.sent[key]
        rate = sum(u.slope for u in self.units.values() if u.growth and u.slope > 0)
        host_proj = headroom / rate / 60 if rate > 0 else INF
        critical, warn = [], []
        if headroom < c["stop_headroom_pct"] / 100 * ram:
            critical.append(f"available memory + free swap {headroom / GB:.1f} GB is under {c['stop_headroom_pct']:g}% of RAM")
        if self.psi_high_since is not None and now - self.psi_high_since >= c["stop_psi_sustain_s"]:
            critical.append(f"memory pressure (full, avg10) {host.mem_full10:.0f}% has stayed over "
                            f"{c['stop_psi_full_avg10']:g}% for {now - self.psi_high_since:.0f} s")
        if host_proj < c["warn_projection_min"]:
            warn.append(f"growing units project memory exhaustion in {host_proj:.0f} min")
        if host.mem_full60 is not None and host.mem_full60 > c["warn_psi_full_avg60"]:
            warn.append(f"memory pressure (full, avg60) {host.mem_full60:.0f}% is over {c['warn_psi_full_avg60']:g}%")
        self.host_level = STOP if critical else WARN if warn else NOTICE if host_proj < c["notice_projection_min"] else 0
        self.host_reasons = critical + warn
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
                kind = "notice" if stage == NOTICE else "warn"
                self.report_safely(now, kind, unit.key, lambda unit=unit, proj=proj: self.unit_fields(unit, now, proj))
        if self.host_level >= WARN:
            level = "critical" if self.host_level == STOP else "warn"
            self.report_safely(now, f"host-{level}", "host", lambda: {"level": level, "reasons": self.host_reasons,
                        **self.host_fields(), "units": self.unit_table()})
        self.would_stop(now)
        self.evaluate_disk(now)

    def would_stop(self, now: float) -> None:
        """The WOULD_STOP_PER_TICK highest STOP-level runaways get a would-stop event each, ranked by evidence: an
        hour-long steady leak first, then 10-minute growth, then the fast path, then slope. The rest are held
        first, so the tick's first logged would-stop counts them and names their units. Nothing is ever stopped."""
        evidence = {"steady leak": 3, "sustained growth": 2, "fast growth": 1}
        runaways = sorted((u for u in self.units.values() if u.stage == STOP),
                          key=lambda u: (u.leak, evidence.get(u.growth, 0), u.slope), reverse=True)
        ranked = list(enumerate(runaways, 1))
        for rank, unit in ranked[WOULD_STOP_PER_TICK:] + ranked[:WOULD_STOP_PER_TICK]:
            def build(unit=unit, rank=rank):
                target, why_not = self.stop_target(unit)
                fields = {"rank": rank, "of": len(runaways), "reasons": self.host_reasons, **self.unit_fields(unit, now)}
                if target is not None:
                    fields["target"] = {"pid": target.pid, "command": target.command()}
                else:
                    fields["no_target"] = why_not
                return fields
            self.report_safely(now, "would-stop", unit.key, build, held=rank > WOULD_STOP_PER_TICK,
                               name={"unit": unit_name(unit), "pid": unit.root.pid, "rank": rank, "of": len(runaways)})

    def stop_target(self, unit: Unit) -> tuple[P | None, str]:
        """One process whose own growth over the qualifying window explains at least half the unit's, or a reason
        why there is none. A unit is never a target wholesale and never on its size alone."""
        members = [self.procs[pid] for pid in unit.members if pid in self.procs]
        eligible = [p for p in members if not self.protected(p)]
        if not eligible:
            reasons = sorted({self.protected(p) or "gone" for p in members})
            return None, f"everything in it is protected ({', '.join(reasons)})"
        window = unit.window_min * 60
        grown = {p.pid: self.process_growth(p, unit, window) for p in eligible}
        best = max(eligible, key=lambda p: grown[p.pid])
        if grown[best.pid] <= 0 or grown[best.pid] < 0.5 * unit.slope * window:
            return None, (f"no stoppable process explains its growth (largest: pid {best.pid} grew "
                          f"{max(grown[best.pid], 0) / GB:.1f} GB of the unit's {unit.slope * window / GB:.1f} GB "
                          f"in {unit.window_min:g} min)")
        return best, ""

    # ------------------------------------------------ event fields (built only when logged)

    def host_fields(self) -> dict:
        host = self.host
        return {"ram_bytes": host.total, "available_bytes": host.available, "swap_free_bytes": host.swap_free,
                "psi_mem_full_avg10": host.mem_full10, "psi_mem_full_avg60": host.mem_full60,
                "psi_io_full_avg60": host.io_full60}

    def unit_fields(self, unit: Unit, now: float, proj: float | None = None) -> dict:
        root, owner = unit.root, unit.owner
        top = max((self.procs[pid] for pid in unit.members if pid in self.procs), key=lambda p: p.rss or 0, default=root)
        fields = {
            "unit": unit_name(unit), "unit_kind": unit.kind, "pid": root.pid, "command": root.command(),
            "top_process": {"pid": top.pid, "command": top.command()},
            "cwd": last_part(self.fs.cwd(root.pid)), "owner": owner.get("terminal") or None, "owner_via": owner["via"],
            "size_bytes": unit.size, "peak_bytes": unit.peak, "pct_ram": rounded(100 * unit.size / self.host.total, 1),
            "size_basis": ("cgroup memory.current minus page cache, plus shmem and swap" if unit.kind == "scope" else
                           "summed RSS + swap of its processes; pages shared between them are counted more than once"),
            "growth": unit.growth, "slope_gb_h": rounded(unit.slope * 3600 / GB), "window_min": unit.window_min,
            "r2": rounded(unit.r2), "projected_exhaustion_min": rounded(proj if proj is not None else unit.proj, 1),
            **self.host_fields(),
        }
        if unit.kind == "scope":
            fields["processes"] = len(unit.members)
        if unit.leak:
            fields["leak_fit"] = {"slope_gb_h": rounded(unit.leak_fit[0] * 3600 / GB), "r2": rounded(unit.leak_fit[1]),
                                  "window_min": self.cfg["leak_window_min"]}
        lease = owner.get("lease")
        if lease:
            fields["lease"] = {"pool": lease["pool"], "slot": lease["slot"], "name": lease["name"],
                               "age_min": rounded((now - lease["started"]) / 60, 1)}
            name = lease["name"]
            if lease["pool"] == "job" and name:
                fields["log"] = f"{name}.log"
                fields["journal"] = f"journalctl --user -u gate-job-{name}"
        return fields

    def unit_table(self, rows: int = 10) -> list[dict]:
        top = sorted(self.units.values(), key=lambda u: u.size, reverse=True)[:rows]
        return [{"size_bytes": u.size, "slope_gb_h": rounded(u.slope * 3600 / GB) if u.growth else None,
                 "owner": u.owner.get("terminal") or None, "pid": u.root.pid, "processes": len(u.members),
                 "command": u.root.command()} for u in top]

    # ------------------------------------------------ disk

    def top_writers(self, count: int = 3) -> list[tuple[Unit, P, float]]:
        """The processes with the highest recent write_bytes rate (at least disk_writer_min_mb_s), highest first."""
        if not self.write_interval:
            return []
        rows = [(unit, self.procs[pid], written / self.write_interval) for unit in self.units.values()
                for pid, written in unit.writes.items() if pid in self.procs]
        rows = [row for row in rows if row[2] >= self.cfg["disk_writer_min_mb_s"] * MB]
        return sorted(rows, key=lambda row: row[2], reverse=True)[:count]

    def evaluate_disk(self, now: float) -> None:
        """Low disk is a host episode: from the first notice, warn or critical until the disk is out of all three.
        Each level is logged once per episode, listing the processes that look like the writers. write_bytes
        counts writes to every filesystem, so that list is evidence, not proof."""
        c, host = self.cfg, self.host
        critical = host.disk_free < c["stop_disk_free_gb"] * GB
        assessed = (self.table_at, critical)  # rates and the fill fit change only with the unit table
        if assessed == self.disk_assessed or not self.write_interval:
            return  # unchanged, or the first scan: no write rates yet to name the writers by
        self.disk_assessed = assessed
        result = fit(self.disk_hist, now, c["sustained_window_min"] * 60)
        loss = -result[0] if result and result[0] < 0 else 0.0
        proj = host.disk_free / loss / 60 if loss else INF
        level = ("critical" if critical else "warn" if proj < c["warn_projection_min"] else
                 "notice" if proj < c["notice_projection_min"] else None)
        if level is None:
            self.disk_logged.clear()  # the episode is over
            return
        if level in self.disk_logged:
            return

        def build() -> dict:
            writers = self.top_writers()
            return {"level": level, "disk_path": c["disk_path"], "disk_free_bytes": host.disk_free,
                    "fill_gb_h": rounded(loss * 3600 / GB), "projected_full_min": rounded(proj, 1),
                    "writers": [{"pid": p.pid, "command": p.command(), "mb_s": rounded(rate / MB, 1),
                                 "unit": unit_name(unit), "owner": unit.owner.get("terminal") or None,
                                 "owner_via": unit.owner["via"]} for unit, p, rate in writers],
                    "writers_note": "evidence, not proof: write_bytes counts writes to every filesystem",
                    "open_directories": self.directories(writers[0][0]) if writers else []}
        if self.report_safely(now, f"disk-{level}", "disk", build):
            self.disk_logged.add(level)

    def directories(self, unit: Unit) -> list[str]:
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
                    counts[last_part(os.path.dirname(target)) + (" (deleted files)" if deleted else "")] += 1
        return [f"{d} ({n})" for d, n in counts.most_common(5)]


# ---------------------------------------------------------------- service plumbing

class Notifier:
    """sd_notify over a datagram socket; a no-op outside systemd."""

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


def raised_at(exc: BaseException) -> str | None:
    """`runaway-watch.py:<line>` of the last traceback frame in this file, or None if none is."""
    where, tb = None, exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename == __file__:
            where = f"{Path(__file__).name}:{tb.tb_lineno}"
        tb = tb.tb_next
    return where


def shrink(value, chars: int, items: int):
    """Every string in a record cut to `chars` and every list to its first `items`."""
    if isinstance(value, str):
        return value if len(value) <= chars else value[:chars] + "[...]"
    if isinstance(value, list):
        return [shrink(item, chars, items) for item in value[:items]]
    if isinstance(value, dict):
        return {key: shrink(item, chars, items) for key, item in value.items()}
    return value


# What identifies an event, kept exact while the rest of a long record is cut.
CORE = ("t", "event", "host", "level", "unit", "pid", "rank", "of", "reasons")
# (characters per string, entries per list), tried in order: strings are cut before list entries are dropped.
CLIPS = ((512, 20), (96, 20), (48, 20), (48, 10), (24, 5), (24, 3))


def cut_forms(record: dict):
    """Ever shorter forms of a record: every string other than the CORE fields cut, then lists cut to their first
    entries, then everything but CORE dropped, then CORE cut too, and at last only its time, event and host."""
    core = {key: record[key] for key in CORE if key in record}
    for chars, items in CLIPS:
        yield {**shrink(record, chars, items), **core}
    yield core
    yield shrink(core, 96, 3)
    yield {key: shrink(record[key], 64, 0) for key in ("t", "event", "host") if key in record}  # under 1.5 KB


def render(record: dict) -> str:
    """One JSON line of at most LINE_MAX_BYTES; ASCII only, so control characters arrive escaped. A record that
    would be longer is logged in the first of its cut_forms that fits, marked "clipped"."""
    line = json.dumps(record, default=str, ensure_ascii=True)
    for form in cut_forms(record):
        if len(line) <= LINE_MAX_BYTES:
            break
        line = json.dumps({**form, "clipped": True}, default=str, ensure_ascii=True)
    return line


def stdout_log(record: dict) -> None:
    """One JSON object per line on stdout."""
    try:
        print(render(record), flush=True)
    except (OSError, ValueError):
        pass


def make_observer(cfg: dict) -> Observer:
    return Observer(cfg, ProcFS(), stdout_log)


def unsupported() -> int:
    stdout_log({"event": "unsupported", "host": HOST, "platform": sys.platform,
                "detail": "runaway-watch reads /proc and cgroup v2; it runs on Linux only"})
    return 2


def serve(args: argparse.Namespace) -> int:
    if not LINUX:
        return unsupported()
    cfg, problems = load_config(Path(args.config))
    observer = make_observer(cfg)
    notify = Notifier()
    stopping = []
    signal.signal(signal.SIGTERM, lambda *_: stopping.append(1))
    signal.signal(signal.SIGINT, lambda *_: stopping.append(1))
    stdout_log({"t": round(time.time(), 1), "event": "started", "host": HOST, "config_problems": problems or None,
                "detail": "observe-only: logs events, acts on nothing"})
    notify("READY=1")
    next_full, frozen = 0.0, False
    while not stopping:
        now = time.time()
        try:
            observer.light_tick(now)
            if now >= next_full:
                observer.full_tick(now)
                next_full = now + cfg["full_tick_s"]
                if not frozen:
                    gc.collect()
                    gc.freeze()  # startup objects never need scanning again
                    frozen = True
            observer.evaluate(now)
        except Exception as exc:  # a bad tick must not stop the observer
            observer.failed(now, exc, "tick")
        notify("WATCHDOG=1")
        time.sleep(max(0.2, cfg["light_tick_s"] - (time.time() - now)))
    notify("STOPPING=1")
    return 0


def once(args: argparse.Namespace) -> int:
    if not LINUX:
        return unsupported()
    cfg, problems = load_config(Path(args.config))
    observer = make_observer(cfg)
    now = time.time()
    observer.light_tick(now)
    observer.full_tick(now)
    stdout_log({"t": round(now, 1), "event": "host", "host": HOST, "config_problems": problems or None,
                "disk_path": cfg["disk_path"], "disk_free_bytes": observer.host.disk_free, **observer.host_fields()})
    for row in observer.unit_table():
        stdout_log({"event": "unit", **row})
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

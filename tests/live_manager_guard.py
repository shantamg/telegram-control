"""Keep every test away from the live service managers.

A test that reaches the real `systemctl --user` acts on the owner's running user
manager: a `daemon-reload` from a test re-arms every path unit on the machine,
and on 2026-12-07 one such reload failed a path unit for good. Every test module
imports this module first (test_live_manager_guard.py checks that). Importing it:

- puts stand-ins for the manager CLIs at the front of PATH. A stand-in records
  the call, says so on stderr and exits 1;
- refuses, in this process, to start a real manager CLI however it is named
  (an absolute path, or a PATH that skips the stand-ins): it records the call
  and raises PermissionError;
- points XDG_RUNTIME_DIR at an empty directory and the system bus at a socket
  that does not exist, and drops DBUS_SESSION_BUS_ADDRESS, so a real manager CLI
  that a child process starts by itself cannot connect to anything. A child given
  an environment built from scratch has no runtime directory and cannot either.

A test during which a stand-in ran or a real CLI was refused fails, naming the
call. Known limit: a child process that starts a real manager CLI by itself is
not named here; it reaches no manager, and the journal count before and after a
suite run (docs/IMPLEMENTATION_NOTES.md) is the end-to-end check.

A test that needs a manager CLI puts its own fake ahead of these on PATH, or
injects a runner.
"""

from __future__ import annotations

import atexit
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MANAGER_COMMANDS = ("systemctl", "systemd-run", "loginctl", "launchctl")

ROOT = Path(tempfile.mkdtemp(prefix="live-manager-guard-"))
atexit.register(shutil.rmtree, ROOT, True)
BIN = ROOT / "bin"
RUNTIME = ROOT / "runtime"
CALLS = ROOT / "calls.log"
BIN.mkdir()
RUNTIME.mkdir(mode=0o700)
CALLS.touch()

for name in MANAGER_COMMANDS:
    stand_in = BIN / name
    stand_in.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"{name} $*\" >> '{CALLS}'\n"
        f"echo \"live-manager guard: a test ran '{name} $*'. Put a fake {name} on PATH "
        "or inject a runner; tests never reach the live manager.\" >&2\n"
        "exit 1\n"
    )
    stand_in.chmod(0o755)

SYSTEM_DIRS = ("/bin", "/usr/bin", "/sbin", "/usr/sbin")
# The manager CLIs a test must not start: those installed here, and any at a system path even where absent
# (a Linux run must also catch the `/bin/launchctl` a macOS run would reach).
REAL = {
    os.path.realpath(found)
    for name in MANAGER_COMMANDS
    for directory in [*os.environ.get("PATH", "").split(os.pathsep), *SYSTEM_DIRS]
    if (found := shutil.which(name, path=directory or "."))
} | {f"{directory}/{name}" for directory in SYSTEM_DIRS for name in MANAGER_COMMANDS}

os.environ["PATH"] = f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}"
os.environ["XDG_RUNTIME_DIR"] = str(RUNTIME)
os.environ["DBUS_SYSTEM_BUS_ADDRESS"] = f"unix:path={ROOT / 'system_bus_socket'}"
os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)


def record(call: str) -> None:
    with CALLS.open("a") as log:
        log.write(call + "\n")


def calls() -> list[str]:
    return CALLS.read_text().splitlines()


_popen_init = subprocess.Popen.__init__
_popen_signature = inspect.signature(_popen_init)


def _program(call: inspect.BoundArguments) -> str | None:
    """The file POSIX Popen would execute for these bound arguments."""
    options = {**call.arguments, **call.arguments.get("kwargs", {})}
    args, executable, cwd = options["args"], options.get("executable"), options.get("cwd")
    if options.get("shell"):
        first = None  # the shell runs, and any lookup it does is a child's own call
    elif isinstance(args, (str, bytes, os.PathLike)):
        first = args
    elif isinstance(args, (list, tuple)) and args:
        first = args[0]
    else:
        return None
    if executable is None and first is None:
        return None
    program = os.fsdecode(executable if executable is not None else first)

    def in_child(path: str) -> str:  # the child resolves a relative path after it enters cwd
        return os.path.join(os.fsdecode(cwd), path) if cwd is not None else path

    if "/" in program:
        return in_child(program)
    directories = os.get_exec_path(options.get("env"))
    for directory in directories:
        candidate = in_child(os.path.join(directory, program))
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    if program in MANAGER_COMMANDS:  # absent here, but another host would find it in a system directory
        return next((os.path.join(d, program) for d in directories if d in SYSTEM_DIRS), None)
    return None


def _refuse_real_managers(self, *args, **options):
    call = _popen_signature.bind(self, *args, **options)
    found = _program(call)
    if found and (os.path.abspath(found) in REAL or os.path.realpath(found) in REAL):
        command = call.arguments["args"]
        record(os.fsdecode(command) if isinstance(command, (str, bytes, os.PathLike))
               else " ".join(map(str, command)))
        raise PermissionError(f"live-manager guard: refused to run the real {found}; use a fake or a runner")
    _popen_init(self, *args, **options)


subprocess.Popen.__init__ = _refuse_real_managers


_reported = len(calls())
_run = unittest.TestCase.run


def _run_and_check(self, result=None):
    """Run the test, then fail it if it reached a manager CLI since the last check."""
    global _reported
    outcome = _run(self, result)
    reached = calls()
    if len(reached) > _reported:
        new, _reported = reached[_reported:], len(reached)
        try:
            raise AssertionError("this test reached the live service manager: " + "; ".join(new))
        except AssertionError:
            (result if result is not None else outcome).addFailure(self, sys.exc_info())
    return outcome


unittest.TestCase.run = _run_and_check

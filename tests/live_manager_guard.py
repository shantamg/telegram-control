"""Keep every test away from the live service managers.

A test that reaches the real `systemctl --user` acts on the owner's running user
manager: a `daemon-reload` from a test re-arms every path unit on the machine,
and on 2026-12-07 one such reload failed a path unit for good. Every test module
imports this module first (test_live_manager_guard.py checks that). Importing it:

- puts stand-ins for the manager CLIs at the front of PATH. A stand-in records
  the call, says so on stderr and exits 1, and the test that made the call fails;
- points XDG_RUNTIME_DIR at an empty directory and drops DBUS_SESSION_BUS_ADDRESS,
  so a real `systemctl --user` found through another PATH cannot connect either.

A test that needs a manager CLI puts its own fake ahead of these on PATH, or
injects a runner.
"""

import atexit
import os
import shutil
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

os.environ["PATH"] = f"{BIN}{os.pathsep}{os.environ.get('PATH', '')}"
os.environ["XDG_RUNTIME_DIR"] = str(RUNTIME)
os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)


def calls() -> list[str]:
    return CALLS.read_text().splitlines()


_reported = len(calls())
_run = unittest.TestCase.run


def _run_and_check(self, result=None):
    """Run the test, then fail it if it reached a stand-in since the last check."""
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

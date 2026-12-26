#!/usr/bin/env python3
"""Record exact provider session IDs and layout metadata on local Herdr terminals."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time


DOC = "herdr-app"
ADDRESS = re.compile(r"t[0-9a-z]+")
SESSION_ID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
PROVIDERS = {"codex": "codex", "claude-code": "claude", "claude": "claude"}
PROVIDER_HOME = {"codex": "CODEX_HOME", "claude": "CLAUDE_CONFIG_DIR"}
EXPLICIT_HOME_LABEL = "agent.config_dir_explicit"
SNAPSHOT_TIMEOUT = 1  # seconds; it normally takes about 20 ms
SNAPSHOT_RETRY = 60  # seconds on terminal.list after a snapshot failed
PLACEMENT_LABELS = ("agent.space_id", "agent.space_name", "agent.tab_id", "agent.tab_name")


class HistoryError(RuntimeError):
    pass


def hc_command() -> str:
    installed = Path.home() / ".local/bin/hc"
    return str(installed) if os.access(installed, os.X_OK) else "hc"


def rpc(calls, timeout=20):
    request = "".join(
        json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n"
        for i, (method, params) in enumerate(calls, 1)
    )
    result = subprocess.run([hc_command(), "connect"], input=request, capture_output=True,
                            text=True, timeout=timeout, check=True)
    replies = {}
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if "id" in message:
            replies[message["id"]] = message
    return [replies.get(i, {"error": {"message": "no reply"}}) for i in range(1, len(calls) + 1)]


def snapshot(timeout=SNAPSHOT_TIMEOUT):
    """Every terminal's facts, from the first line of Herdr's event stream."""
    stream = subprocess.Popen([hc_command(), "events", "--json"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        line, deadline = b"", time.monotonic() + timeout
        while not line.endswith(b"\n"):
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([stream.stdout], [], [], left)[0]:
                raise HistoryError("Herdr Core sent no terminal snapshot in time.")
            chunk = os.read(stream.stdout.fileno(), 1 << 20)
            if not chunk:
                raise HistoryError("Herdr Core closed the event stream.")
            line += chunk.partition(b"\n")[0] + (b"\n" if b"\n" in chunk else b"")
    finally:
        stream.kill()
        stream.communicate()
    event = json.loads(line)
    terminals = (event.get("params") or event).get("terminals")
    if not isinstance(terminals, list):
        raise HistoryError("Herdr Core sent no terminal snapshot.")
    return terminals


class Terminals:
    """Reads every terminal's facts: the snapshot, or terminal.list when it fails.

    terminal.list also asks every remote machine, which can take 3 s, and this
    module uses only local terminals.
    """

    def __init__(self):
        self.snapshot_after = 0

    def read(self):
        if time.monotonic() >= self.snapshot_after:
            try:
                return snapshot()
            except (HistoryError, OSError, ValueError, AttributeError):
                self.snapshot_after = time.monotonic() + SNAPSHOT_RETRY
        return result(rpc([("terminal.list", {})])[0])["terminals"]


def result(reply):
    if "error" in reply:
        raise HistoryError(reply["error"].get("message", "Herdr Core request failed."))
    return reply["result"]


def contains(node, address):
    if isinstance(node, dict):
        content = node.get("content")
        if isinstance(content, dict) and content.get("terminal") == address:
            return True
        return any(contains(v, address) for v in node.values())
    if isinstance(node, list):
        return any(contains(v, address) for v in node)
    return False


def find_placement(spaces, address):
    for space in spaces:
        for tab in space.get("tabs", []):
            if contains(tab.get("root"), address):
                return space, tab
    return None, None


def placement_labels(spaces, address):
    space, tab = find_placement(spaces, address)
    if tab is None:
        return {}
    return {
        key: value for key, value in zip(
            PLACEMENT_LABELS, (space.get("id"), space.get("name"), tab.get("id"), tab.get("name")),
        ) if isinstance(value, str)
    }


def provider_home(pid, provider):
    """Resolve the observed home; empty means Claude default, None means unknown."""
    key = PROVIDER_HOME[provider]
    try:
        if sys.platform.startswith("linux"):
            environment = Path(f"/proc/{pid}/environ").read_bytes()
            if not environment:
                return None
            values = environment.split(b"\0")
            path = next((os.fsdecode(value).split("=", 1)[1] for value in values
                         if value.startswith(key.encode() + b"=")), "")
        elif sys.platform == "darwin":
            # ps can read the environment of another process owned by this user.
            # Extract only the provider directory and never log the output.
            command = subprocess.check_output(["/bin/ps", "eww", "-p", str(pid), "-o", "command="],
                                              text=True, errors="replace", timeout=5)
            if not command.strip():
                return None
            matches = list(re.finditer(rf"(?:^| ){key}=(.*?)(?= [A-Za-z_][A-Za-z0-9_]*=|\n|$)", command))
            path = matches[-1][1] if matches else ""
        else:
            return None
        if provider == "claude" and not path:
            return ""
        directory = Path(path) if path else Path.home() / f".{provider}"
        if directory.is_absolute():
            return directory.resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def live_session_id(row, processes=None):
    # The handoff already resolves Claude's PID-owned metadata and Codex's
    # exact open rollout. A recent transcript in the same cwd is not evidence.
    from herdr_telegram import StoreError, agent_process, provider_session_id

    app = (row.get("status") or {}).get("app") or (row.get("foreground") or {}).get("name")
    provider = PROVIDERS.get(app)
    if provider is None or not row.get("pid"):
        return None
    try:
        pid = agent_process(row["pid"], app, caller=None, processes=processes)
        config_dir = provider_home(pid, provider)
        identity = provider_session_id(pid, app, row.get("labels") or {}, config_dir=config_dir or None)
    except (OSError, subprocess.SubprocessError, StoreError):
        return None
    if isinstance(identity, str) and SESSION_ID.fullmatch(identity):
        return provider, identity, config_dir
    return None


def changed_labels(row, spaces, processes=None):
    """The labels this terminal should have and does not."""
    old = row.get("labels") or {}
    session = live_session_id(row, processes)
    if session is None and not old.get("agent.session"):
        return {}
    labels = placement_labels(spaces, row["address"])
    if session is not None:
        labels.update({"agent.kind": session[0], "agent.session": session[1]})
        config_dir = session[2]
        # An unreadable environment must not erase a known Claude override
        # for the same conversation. A new session cannot use its old pin.
        if not (session[0] == "claude" and config_dir is None and old.get("agent.session") == session[1]):
            default = (Path.home() / f".{session[0]}").resolve()
            if config_dir or old.get("agent.config_dir"):
                labels["agent.config_dir"] = str(config_dir) if config_dir else ""
            explicit = session[0] == "claude" and bool(config_dir)
            if explicit or old.get(EXPLICIT_HOME_LABEL):
                labels[EXPLICIT_HOME_LABEL] = session[1] if explicit else ""
            personal = config_dir in ("", default)
            if personal or old.get("agent.personal_home"):
                labels["agent.personal_home"] = session[1] if personal else ""
    return {key: value for key, value in labels.items() if old.get(key) != value}


def record_sessions(terminals=None):
    from herdr_telegram import process_table

    rows = (terminals or Terminals()).read()
    spaces = (result(rpc([("doc.get", {"name": DOC})])[0]).get("value") or {}).get("spaces", [])
    try:
        processes = process_table()
    except (OSError, subprocess.SubprocessError):
        processes = None  # each terminal then looks for itself
    changes = []
    for row in rows:
        if row["state"] != "live" or not ADDRESS.fullmatch(row["address"]):
            continue
        # A PID in the shared table can have been reused since. Only a fresh
        # look decides what is written.
        changed = changed_labels(row, spaces, processes) and changed_labels(row, spaces)
        if changed:
            changes.append(("terminal.label", {"terminal": row["address"], "labels": changed}))
    if changes:
        rpc(changes)


def watch():
    entry = Path(__file__)
    release = entry.resolve()
    terminals = Terminals()
    # A host service starts the new release when the fleet symlink changes.
    while entry.resolve() == release:
        try:
            record_sessions(terminals)
        except (HistoryError, OSError, ValueError, subprocess.SubprocessError):
            # Core startup or reload can briefly make the local registry unavailable.
            time.sleep(5)
        else:
            time.sleep(2)


if __name__ == "__main__":
    if sys.argv[1:] == ["--watch"]:
        watch()
    elif sys.argv[1:]:
        raise SystemExit("usage: herdr_history.py [--watch]")
    else:
        record_sessions()

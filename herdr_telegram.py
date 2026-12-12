#!/usr/bin/python3
"""Link a Telegram Control topic to a live Herdr agent."""

from __future__ import annotations

import argparse
import base64
import binascii
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time
import unicodedata

import desk_ask_links
import detached_worker
import helper_paths
import herdr_photos
import herdr_screen
import mac_bot
import owner_alert
import telegram_bridge as bridge
import telegram_formatting
import topic_icons
import voice_responses
from durable_store import DurableStore, HerdrReceiptStage, StoreError, SurfaceBinding


TARGET_TYPE = "herdr"
RELAY_CONFIG = helper_paths.CONFIG_DIR / "herdr-relay.json"
SSH_ALIAS = re.compile(r"[a-z][a-z0-9-]{0,60}")
MESSAGE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RELAY_TEXT_LIMIT = 150_000
TEXT_LIMIT = 40_000
QUESTION_LIMIT = 3_500
PHOTO_BASE64_LIMIT = ((herdr_photos.MAX_BYTES + 2) // 3) * 4
SCRIPT = Path(__file__).resolve()
HC = helper_paths.resolve_binary(
    "herdr_core_binary",
    Path.home() / ".local" / "bin" / "hc",
    Path("/opt/homebrew/bin/hc"),
    Path("/usr/local/bin/hc"),
    command_name="hc",
)
ADDRESS = re.compile(r"t[0-9a-z]+")
TICKET = re.compile(r"([1-9][0-9]*):([a-f0-9]{32})")
AGENT_PROGRAMS = {"claude-code": "claude"}
STALE_LINK = "The linked Herdr agent changed or closed. Ask the running agent to continue in Telegram again."
SESSION_ID = re.compile(r"[0-9a-fA-F-]{36}")
ENDED_TEXT = "This session ended; the topic is closed."
OUTBOUND_IDLE_DAYS = 7
# What a hub without `unlink` answers: the generic refusal, or the outbound one.
OLD_HUB_REFUSALS = ("Unsupported Herdr action.", "This outbound Herdr relay supports")
# Operations that count as a post to an outbound-only topic.
POST_OPERATIONS = ("herdr-topic", "herdr-text", "herdr-photo", "herdr-voice", "herdr-ask")


# Agents accept typed input mid-turn (Claude Code and Codex queue it), so a
# working agent can take a Telegram prompt now. Anything else (a permission
# dialog, an error) must not receive keystrokes; the inbox retries later.
DELIVERABLE_STATUSES = {"idle", "done", "working"}


class HerdrBusy(StoreError):
    """The agent cannot take input yet; the durable inbox should retry quietly."""


@dataclass(frozen=True)
class Terminal:
    address: str
    target_id: str
    cwd: Path
    status: str
    # The Herdr space the session runs in (labels `space` or `agent.space_name`).
    space: str | None = None
    # The desk labels `desk` sets on the terminal: its desk folder and role,
    # and the session's name. A lead binding is keyed by machine and desk.
    desk: str | None = None
    role: str | None = None
    name: str | None = None
    created_ms: int | None = None


SPACE_NAME_LIMIT = 64
DESK_PATH_LIMIT = 1024
ROLE = re.compile(r"[a-z][a-z-]{0,31}")
LEAD_STATE = "herdr-lead:"


def space_name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    name = " ".join(value.split())
    return name if 0 < len(name) <= SPACE_NAME_LIMIT else None


def terminal_space(labels: dict) -> str | None:
    return space_name(labels.get("space")) or space_name(labels.get("agent.space_name"))


def desk_path(value: object) -> str | None:
    """An absolute desk folder from a label or a request; anything else is None."""
    if not isinstance(value, str) or not value.startswith("/") or len(value) > DESK_PATH_LIMIT:
        return None
    if any(ord(char) < 32 for char in value) or ".." in Path(value).parts:
        return None
    return str(Path(value))


def desk_labels(row: dict, labels: dict) -> dict:
    """The desk identity Herdr carries for a terminal: desk, role and session name."""
    role = labels.get("role")
    where = labels.get("where")
    named = space_name(row.get("name")) or (
        space_name(where.rpartition(" / ")[2]) if isinstance(where, str) else None
    )
    created = row.get("created_ms")
    return {
        "desk": desk_path(labels.get("desk")),
        "role": role if isinstance(role, str) and ROLE.fullmatch(role) else None,
        "name": named,
        "created_ms": created if isinstance(created, int) and not isinstance(created, bool) else None,
    }


def is_lead(terminal: Terminal) -> bool:
    return terminal.role == "lead" and terminal.desk is not None


def terminal_machine(terminal_address: str) -> str:
    """The peer machine of a receiver-side address, or "" for the receiver's own."""
    machine, separator, _ = terminal_address.partition("/")
    return machine if separator else ""


def lead_key(terminal: Terminal) -> str:
    return f"{LEAD_STATE}{terminal_machine(terminal.address)}:{terminal.desk}"


def lead_topic_name(terminal: Terminal) -> str:
    """A desk lead's topic is named after its desk ("lovely lead"), never its session.

    The topic belongs to the desk and outlives each lead session, so a
    renewal or takeover (a session named "lovely-lead-renew") never shows.
    """
    return f"{Path(terminal.desk or '/desk').name or 'desk'} lead"


def hc(*args: str, timeout: int = 8) -> dict:
    environment = os.environ.copy()
    environment.pop("HC_TERMINAL_ID", None)
    try:
        result = subprocess.run(
            [str(HC), *args, "--json"],
            env=environment,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        payload = json.loads(result.stdout if result.returncode == 0 else result.stderr)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise StoreError("Could not confirm the result from Herdr Core.") from None
    if not isinstance(payload, dict):
        raise StoreError("Herdr Core returned an invalid result.")
    if result.returncode != 0:
        kind = (payload.get("error") or {}).get("kind")
        if kind in {"not_found", "finished", "needs_target"}:
            raise StoreError(STALE_LINK)
        if kind in {"blocked", "status_mismatch"}:
            raise HerdrBusy("The Herdr agent is not ready for input (waiting in its pane).")
        raise StoreError("Could not confirm the result from Herdr Core.")
    return payload


def agent_process(root: int, app: str, *, caller: int | None) -> int:
    """Find the live agent process even when its foreground tool is a child."""
    commands = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,ppid=,comm="], text=True, timeout=5
    )
    processes = {}
    for line in commands.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) == 3:
            pid, parent, command = fields
            processes[int(pid)] = (int(parent), Path(command).name)

    def parents(pid: int) -> list[int]:
        lineage = []
        while pid > 1 and pid in processes and pid not in lineage:
            lineage.append(pid)
            pid = processes[pid][0]
        return lineage

    program = AGENT_PROGRAMS.get(app, app)
    matches = []
    for pid, (_, command) in processes.items():
        if command == program:
            lineage = parents(pid)
            if root in lineage:
                matches.append((lineage.index(root), pid))
    matches.sort()
    if not matches or (len(matches) > 1 and matches[0][0] == matches[1][0]):
        raise StoreError("Could not identify a single running agent in this Herdr terminal.")
    pid = matches[0][1]
    if caller is not None and pid not in parents(caller):
        raise StoreError("Run this command from the agent inside the Herdr terminal.")
    return pid


def provider_session_id(pid: int, app: str, labels: dict, *, config_dir: Path | None = None) -> str | None:
    """Recognize an exact provider ID when the process publishes one."""
    provider = AGENT_PROGRAMS.get(app, app)
    label = labels.get(f"{provider}.session", "")
    if isinstance(label, str) and label.startswith(f"{pid}:"):
        return label.split(":", 1)[1]
    if provider == "claude":
        try:
            session = json.loads(
                ((config_dir or Path.home() / ".claude") / "sessions" / f"{pid}.json").read_text()
            )
            if isinstance(session, dict) and session.get("pid") == pid:
                value = session.get("sessionId")
                if isinstance(value, str) and SESSION_ID.fullmatch(value):
                    return value
        except (OSError, ValueError):
            pass
    if provider == "codex":
        try:
            result = subprocess.run(
                ["lsof", "-a", "-p", str(pid), "-Fn"],
                capture_output=True, text=True, timeout=4,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        # An open rollout is tied to this exact process. Sorting files in
        # the workspace by recency would conflate agents working in parallel.
        ids = {
            match[1] for line in result.stdout.splitlines()
            if (match := re.search(r"/rollout-[^/]*-([0-9a-fA-F-]{36})\.jsonl$", line))
        }
        if len(ids) == 1:
            return ids.pop()
    return None


def current_terminal_address() -> str:
    """This process's Herdr terminal, even when the agent scrubbed HC_* variables.

    Codex runs tool commands with a filtered environment, so HC_TERMINAL_ID may
    be absent. Fall back to the live terminal whose root process is one of our
    ancestors; inspect_terminal still verifies the agent lineage afterwards.
    """
    address = os.environ.get("HC_TERMINAL_ID", "")
    if ADDRESS.fullmatch(address):
        return address
    commands = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,ppid="], text=True, timeout=5
    )
    parent = {}
    for line in commands.splitlines():
        fields = line.split()
        if len(fields) == 2:
            parent[int(fields[0])] = int(fields[1])
    ancestors, pid = set(), os.getpid()
    while pid > 1 and pid not in ancestors:
        ancestors.add(pid)
        pid = parent.get(pid, 0)
    matches = []
    for row in hc("ls").get("terminals", []):
        candidate = row.get("address", "")
        if row.get("state") != "live" or not ADDRESS.fullmatch(candidate):
            continue
        detail = hc("get", candidate)
        if int(detail.get("pid") or 0) in ancestors:
            matches.append(candidate)
    if len(matches) != 1:
        raise StoreError("Run this from an agent in a local Herdr terminal.")
    return matches[0]


def same_user_processes(*pids: int) -> bool:
    """Whether every process runs as this process's Unix user."""
    owners = subprocess.check_output(
        ["/bin/ps", "-o", "uid=", "-p", ",".join(str(pid) for pid in pids)], text=True, timeout=5
    ).split()
    return len(owners) == len(set(pids)) and all(owner == str(os.getuid()) for owner in owners)


def inspect_terminal(address: str, *, from_agent: bool = False, same_user: bool = False) -> Terminal:
    """Inspect a live Herdr terminal and identify its agent.

    from_agent requires the caller to descend from that agent. same_user is
    the weaker check for the explicit lead-topic path (`--terminal`, `--to`):
    the terminal's processes run as the caller's Unix user.
    """
    if not ADDRESS.fullmatch(address):
        raise StoreError("Run this from an agent in a local Herdr terminal.")
    row = hc("get", address)
    status = row.get("status") or {}
    if row.get("state") != "live" or row.get("address") != address:
        raise StoreError(STALE_LINK)
    if not status.get("app") or not row.get("pid") or not row.get("created_ms"):
        raise StoreError("Herdr has not identified an agent in this terminal yet.")
    pid = agent_process(
        int(row["pid"]), status["app"], caller=os.getpid() if from_agent else None
    )
    if same_user and not same_user_processes(int(row["pid"]), pid):
        raise StoreError(f"Herdr terminal {address} does not run as this user.")
    started = subprocess.check_output(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        env={**os.environ, "TZ": "UTC", "LC_ALL": "C"},
        text=True,
        timeout=5,
    ).strip()
    core_id = (hc("server", "status").get("core") or {}).get("id")
    if not core_id or not started:
        raise StoreError("Could not identify the running Herdr agent.")
    labels = row.get("labels") if isinstance(row.get("labels"), dict) else {}
    identity = [
        core_id, address, row["created_ms"], pid, started, status["app"],
        provider_session_id(pid, status["app"], labels),
    ]
    digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    cwd = (row.get("foreground") or {}).get("cwd") or row.get("cwd")
    if not cwd or not Path(cwd).is_absolute():
        raise StoreError("The Herdr terminal's working directory is unavailable.")
    return Terminal(
        address, f"{address}:{digest}", Path(cwd),
        screen_status(address, status["app"], status["state"]),
        terminal_space(labels), **desk_labels(row, labels),
    )


def screen_status(address: str, app: str, state: str) -> str:
    """The agent's own status, or "blocked: <what>" when a modal it did not report waits on screen.

    Claude Code's auto-mode setup dialog leaves the status at done, and a
    message typed into it is lost; see herdr_screen. Only Claude Code's screen
    is read: herdr_screen knows its prompt box, and another agent's (Codex
    draws `▔` rows of its own) would look like a modal. A screen that cannot
    be read leaves the reported status.
    """
    if app != "claude-code" or state not in {"idle", "done"}:
        return state
    try:
        screen = str(hc("read", address).get("text") or "")
    except StoreError:
        return state
    dialog = herdr_screen.blocking_dialog(screen)
    return f"blocked: {dialog}" if dialog else state


def relay_configuration() -> dict:
    try:
        return json.loads(RELAY_CONFIG.read_text())
    except FileNotFoundError:
        return {}


def relay_call(alias: str, request: dict, timeout: int = 120) -> dict:
    # A Mac bot delivers only what its own Telegram poll received.
    mac_bot.refuse_relay()
    if not SSH_ALIAS.fullmatch(alias):
        raise StoreError("Invalid Herdr relay SSH alias.")
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", alias, "telegram-control"],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        raise StoreError("The Herdr relay did not respond.") from None
    if not isinstance(payload, dict):
        raise StoreError("The Herdr relay returned an invalid response.")
    if result.returncode != 0:
        raise StoreError(payload.get("error", "The Herdr relay failed."))
    return payload


# --- Pull relay: a peer that cannot reach its hub spools; the hub watches. ---
#
# A peer whose herdr-relay.json says {"hub_mode": "pull"} never connects to
# the hub. It writes each request to SPOOL_DIR as <id>.json and waits up to
# PULL_WAIT seconds for <id>.answer. The hub holds one SSH session per peer on
# the existing restricted receiver key and sends {"action": "watch"}: the peer
# streams its spooled requests over it and takes the answers back. The hub
# runs each request exactly as if the peer had pushed it (serve_peer_request).

SPOOL_ID = re.compile(r"[a-f0-9]{32}")
PULL_WAIT = 30.0
SPOOL_REQUEST_MAX_AGE = 24 * 3600  # an unanswered request this old is dropped
SPOOL_ANSWER_MAX_AGE = 3600  # an answer nobody collected
WATCH_SECONDS = 900  # a watch session ends so the next one runs current code
WATCH_HEARTBEAT = 20.0
WATCH_LINE_LIMIT = RELAY_TEXT_LIMIT + PHOTO_BASE64_LIMIT + 4096
WATCH_PROTOCOL = 1
PEER_RELAY_ACTIONS = ("inspect", "deliver", "desk", "watch", "answer", "stage-image")


def spool_dir() -> Path:
    return helper_paths.CONFIG_DIR / "relay-spool"


def pull_mode() -> bool:
    return relay_configuration().get("hub_mode") == "pull"


def write_private(path: Path, value: dict) -> None:
    """Write JSON next to path and rename it in, so a reader never sees half."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(value, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def spool_request(request: dict, *, now: float | None = None) -> str:
    directory = spool_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Time first, so names sort in the order the requests were made.
    request_id = f"{time.time_ns():016x}"[-16:] + secrets.token_hex(8)
    write_private(directory / f"{request_id}.json",
                  {"id": request_id, "created": time.time() if now is None else now, "request": request})
    return request_id


def sweep_spool(*, now: float | None = None) -> None:
    """Drop answers nobody collected and requests no hub took in a day."""
    now = time.time() if now is None else now
    directory = spool_dir()
    if not directory.is_dir():
        return
    for path in directory.iterdir():
        try:
            age = now - path.stat().st_mtime
            if (path.suffix == ".answer" and age > SPOOL_ANSWER_MAX_AGE) or (
                path.suffix == ".json" and age > SPOOL_REQUEST_MAX_AGE
            ) or (path.name.startswith(".") and age > SPOOL_ANSWER_MAX_AGE):
                path.unlink()
        except FileNotFoundError:
            continue


def pending_requests() -> list[dict]:
    """Spooled requests without an answer, oldest first."""
    directory = spool_dir()
    if not directory.is_dir():
        return []
    pending = []
    for path in sorted(directory.glob("*.json")):
        if not SPOOL_ID.fullmatch(path.stem) or (directory / f"{path.stem}.answer").exists():
            continue
        try:
            entry = json.loads(path.read_text())
        except (FileNotFoundError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("id") == path.stem and isinstance(entry.get("request"), dict):
            pending.append(entry)
    return pending


def store_answer(request_id: object, result: object) -> str:
    """Record the hub's answer once: "stored", or "ignored" for a repeat or unknown id."""
    if not isinstance(request_id, str) or not SPOOL_ID.fullmatch(request_id) or not isinstance(result, dict):
        raise StoreError("The relay answer is invalid.")
    directory = spool_dir()
    request, answer = directory / f"{request_id}.json", directory / f"{request_id}.answer"
    if not request.exists() or answer.exists():
        return "ignored"
    temporary = directory / f".{request_id}.{os.getpid()}.{secrets.token_hex(4)}"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump({"id": request_id, "answered": time.time(), "result": result}, handle)
    try:
        os.link(temporary, answer)  # fails if another answer got there first
    except FileExistsError:
        return "ignored"
    finally:
        temporary.unlink()
    request.unlink(missing_ok=True)
    return "stored"


def take_answer(request_id: str) -> dict | None:
    answer = spool_dir() / f"{request_id}.answer"
    try:
        entry = json.loads(answer.read_text())
    except FileNotFoundError:
        return None
    except ValueError:
        return None  # still being renamed in; the next look reads it
    answer.unlink(missing_ok=True)
    return entry.get("result") if isinstance(entry, dict) else None


def pull_call(request: dict, *, wait: float | None = None) -> dict:
    """Spool a request for the hub and wait for its answer, or report it queued.

    A hub that is down, slow or older never blocks the agent: after `wait`
    seconds the request stays in the spool for the hub's next watch session.
    """
    sweep_spool()
    request_id = spool_request(request)
    deadline = time.monotonic() + (PULL_WAIT if wait is None else wait)
    while True:
        result = take_answer(request_id)
        if result is not None:
            if "error" in result:
                raise StoreError(str(result["error"]))
            return result
        if time.monotonic() >= deadline:
            return {"queued": True, "request_id": request_id}
        time.sleep(0.2)


def hub_call(request: dict, *, timeout: int = 220) -> dict:
    """Send a request to the Telegram hub: pushed over SSH, or pulled from the spool.

    Every peer-to-hub request goes through here, so new peer actions (such as
    alert-owner) travel both ways without their own transport.
    """
    # A Mac bot delivers only what its own Telegram poll received.
    mac_bot.refuse_relay()
    configuration = relay_configuration()
    if configuration.get("hub_mode") == "pull":
        return pull_call(request)
    hub = configuration.get("hub")
    if not hub:
        raise StoreError("This host has no Telegram hub in herdr-relay.json.")
    return relay_call(hub, request, timeout=timeout)


def hub_configured() -> bool:
    # A Mac bot's sessions post through this Mac's own receiver, never a hub.
    if mac_bot.enabled():
        return False
    configuration = relay_configuration()
    return bool(configuration.get("hub")) or configuration.get("hub_mode") == "pull"


class LineChannel:
    """Newline-delimited JSON over raw descriptors, so select() sees every byte."""

    def __init__(self, read_fd: int, write_fd: int, limit: int = WATCH_LINE_LIMIT):
        self.read_fd, self.write_fd, self.limit = read_fd, write_fd, limit
        self.buffer = b""
        self.closed = False

    def send(self, value: dict) -> None:
        data = (json.dumps(value) + "\n").encode()
        while data:
            data = data[os.write(self.write_fd, data):]

    def receive(self, timeout: float) -> dict | None:
        """One JSON line, or None when nothing came in time. EOF sets `closed`."""
        import select

        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if self.closed or remaining <= 0:
                return None
            ready, _, _ = select.select([self.read_fd], [], [], remaining)
            if not ready:
                return None
            chunk = os.read(self.read_fd, 65536)
            if not chunk:
                self.closed = True
                return None
            self.buffer += chunk
            if len(self.buffer) > self.limit and b"\n" not in self.buffer:
                raise StoreError("A relay watch line exceeds the size limit.")
        line, self.buffer = self.buffer.split(b"\n", 1)
        try:
            value = json.loads(line)
        except ValueError:
            raise StoreError("The relay watch stream is invalid.") from None
        if not isinstance(value, dict):
            raise StoreError("The relay watch stream is invalid.")
        return value


def serve_watch(
    channel: LineChannel, *, seconds: float = WATCH_SECONDS, scan: float = 0.5,
    heartbeat: float = WATCH_HEARTBEAT,
) -> dict:
    """Peer side of `watch`: stream spooled requests, store the hub's answers.

    Each pending request is sent once per session; a new session sends every
    unanswered one again, and the hub answers a repeat from its own record.
    Only `answer` is accepted on the stream.
    """
    channel.send({"watch": "ready", "protocol": WATCH_PROTOCOL, "seconds": seconds})
    sent: set[str] = set()
    deadline = time.monotonic() + seconds
    quiet_since = time.monotonic()
    answered = 0
    while time.monotonic() < deadline:
        sweep_spool()
        for entry in pending_requests():
            if entry["id"] not in sent:
                channel.send({"request": entry["request"], "id": entry["id"], "created": entry.get("created")})
                sent.add(entry["id"])
                quiet_since = time.monotonic()
        message = channel.receive(scan)
        if channel.closed:
            return {"watch": "closed", "answered": answered}
        if message is not None:
            if message.get("action") == "answer":
                if store_answer(message.get("id"), message.get("result")) == "stored":
                    answered += 1
            else:
                channel.send({"error": "A watch session accepts only answers."})
        if time.monotonic() - quiet_since >= heartbeat:
            channel.send({"ping": time.time()})
            quiet_since = time.monotonic()
    channel.send({"watch": "done", "answered": answered})
    return {"watch": "done", "answered": answered}


def peer_terminal(machine: str, address: str) -> Terminal:
    peers = relay_configuration().get("peers", {})
    if machine not in peers:
        raise StoreError(STALE_LINK)
    if peers[machine].get("outbound_only") is True:
        raise StoreError("This Herdr host can post to Telegram through its outbound relay.")
    row = relay_call(peers[machine]["ssh"], {"action": "inspect", "address": address}, timeout=20)
    if row["address"] != address or not row["target_id"].startswith(f"{address}:"):
        raise StoreError(STALE_LINK)
    # An older peer's inspect has no space and no desk labels; the receiver
    # then routes as before and treats the session as an ordinary one.
    return Terminal(
        f"{machine}/{address}", f"{machine}/{row['target_id']}", Path(row["cwd"]), row["status"],
        space_name(row.get("space")),
        **desk_labels({"name": row.get("name"), "created_ms": row.get("created_ms")},
                      {"desk": row.get("desk"), "role": row.get("role")}),
    )


def linked_terminal(binding: SurfaceBinding) -> Terminal:
    try:
        address = binding.target_id.split(":", 1)[0]
        machine, separator, remote_address = address.partition("/")
        terminal = peer_terminal(machine, remote_address) if separator else inspect_terminal(address)
    except (OSError, subprocess.SubprocessError):
        raise StoreError(STALE_LINK) from None
    if terminal.target_id != binding.target_id:
        raise StoreError(STALE_LINK)
    return terminal


def outbound_topic(binding: SurfaceBinding) -> bool:
    machine, separator, _ = binding.target_id.split(":", 1)[0].partition("/")
    return bool(separator) and relay_configuration().get("peers", {}).get(machine, {}).get("outbound_only") is True


def git_common_dir(path: Path) -> str | None:
    result = subprocess.run(
        ["/usr/bin/git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def space_groups() -> dict | None:
    """The receiver's `spaces` map (Herdr space -> group display name), if any."""
    spaces = relay_configuration().get("spaces")
    return spaces if isinstance(spaces, dict) else None


def mapped_group(space: str | None) -> str | None:
    spaces = space_groups()
    if not space or spaces is None:
        return None
    group = spaces.get(space)
    if group is None:
        group = next(
            (value for key, value in spaces.items()
             if isinstance(key, str) and key.casefold() == space.casefold()),
            None,
        )
    return group if isinstance(group, str) and group.strip() else None


def routes_by_space(terminal: Terminal) -> bool:
    """Space routing applies only when the receiver has a map and the session has a space."""
    return bool(terminal.space) and space_groups() is not None


DESK_GROUP_MACHINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
CHAT_ID = re.compile(r"-?[0-9]{1,20}")
_reported_desk_problems: set[str] = set()


def desk_group_map() -> tuple[dict[str, str | int], list[str]]:
    """The receiver's valid `desk_groups` entries and a line for each bad one.

    A key is a desk folder (`/home/u/desks/water`) or `machine:/desk/folder`;
    a value is a bound group's display name or its chat id. A bad entry is
    skipped and reported (on stderr once per process, and by check-groups);
    it never stops a link.
    """
    raw = relay_configuration().get("desk_groups")
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        return {}, ["desk_groups must be an object of desk folder -> group name or chat id; ignored."]
    entries: dict[str, str | int] = {}
    problems = []
    for key, value in raw.items():
        machine, separator, folder = key.partition(":") if not key.startswith("/") else ("", "", key)
        desk = desk_path(folder)
        if desk is None or (separator and not DESK_GROUP_MACHINE.fullmatch(machine)):
            problems.append(f"desk_groups key {key!r} is not a desk folder or machine:/desk/folder; skipped.")
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            group: str | int = value
        elif isinstance(value, str) and value.strip():
            group = int(value) if CHAT_ID.fullmatch(value.strip()) else " ".join(value.split())
        else:
            problems.append(f"desk_groups value for {key!r} is not a group name or chat id; skipped.")
            continue
        normalized = f"{machine}:{desk}" if separator else desk
        if normalized in entries:
            problems.append(f"desk_groups names {normalized!r} more than once; the first entry is used.")
            continue
        entries[normalized] = group
    for problem in problems:
        if problem not in _reported_desk_problems:
            _reported_desk_problems.add(problem)
            print(f"herdr-relay.json: {problem}", file=sys.stderr)
    return entries, problems


def desk_group(terminal: Terminal) -> tuple[str, str | int] | None:
    """(map key, group) that `desk_groups` gives this terminal's desk label, if any.

    `machine:/desk` is tried before the bare folder. The machine is the
    receiver's peer name for a peer's terminal, else this host's short name.
    """
    if terminal.desk is None:
        return None
    entries, _ = desk_group_map()
    machine = terminal_machine(terminal.address) or topic_icons.local_machine()
    for key in (f"{machine}:{terminal.desk}", terminal.desk):
        if key in entries:
            return key, entries[key]
    return None


def routes_by_map(terminal: Terminal) -> bool:
    """The receiver's own maps choose the group: by desk label, else by space."""
    return desk_group(terminal) is not None or routes_by_space(terminal)


def select_group(
    store: DurableStore, cwd: Path, name: str | None, *,
    space: str | None = None, default: str | None = None,
    desk: tuple[str, str | int] | None = None, notes: list[str] | None = None,
) -> int:
    """Choose the forum group for a new link.

    Order: the exact `name`; then the group the receiver's `desk_groups` map
    gives for the terminal's desk (`desk`, from desk_group), when it is bound;
    then the group the `spaces` map gives for `space`, when it is bound; then
    the workspace matching `cwd` (project path, then git common dir); then the
    exact `default`, the peer's group. A desk group that is not bound here is
    skipped like an unbound space group, and a line saying so goes to `notes`.
    """
    workspaces = store.connection.execute(
        """
        SELECT w.* FROM forum_workspaces AS w
        JOIN surface_bindings AS root ON root.binding_id = w.forum_binding_id
        WHERE w.state = 'active' AND root.state = 'active'
            AND root.chat_id = w.chat_id AND root.message_thread_id = 0
            AND root.target_type = 'controller' AND root.target_id = 'control'
        ORDER BY w.display_name, w.chat_id
        """
    ).fetchall()
    def named(group: str) -> list:
        return [row for row in workspaces if group.casefold() == row["display_name"].casefold()]

    if name:
        matches = named(name)
    else:
        if desk is not None:
            key, group = desk
            bound = (
                [row for row in workspaces if int(row["chat_id"]) == group]
                if isinstance(group, int) else named(group)
            )
            if len(bound) == 1:
                return int(bound[0]["chat_id"])
            if notes is not None:
                notes.append(
                    f"desk_groups maps {key} to {group!r}, which is "
                    + ("not a bound group here" if not bound else "the name of several bound groups")
                    + "; the topic's group was chosen by space, folder or peer default instead."
                )
        mapped = mapped_group(space)
        # A mapped group that is not bound here yet falls through to the old order.
        if mapped and len(named(mapped)) == 1:
            return int(named(mapped)[0]["chat_id"])
        cwd = cwd.resolve()
        containing = []
        for row in workspaces:
            project = Path(row["project_path"]).resolve()
            if project == cwd or project in cwd.parents:
                containing.append((len(project.parts), row))
        if containing:
            depth = max(depth for depth, _ in containing)
            matches = [row for size, row in containing if size == depth]
        else:
            common = git_common_dir(cwd)
            matches = [
                row for row in workspaces
                if common and git_common_dir(Path(row["project_path"])) == common
            ]
        if not matches and default:
            matches = named(default)
    if len(matches) == 1:
        return int(matches[0]["chat_id"])
    choices = ", ".join(row["display_name"] for row in matches or workspaces)
    if not choices:
        raise StoreError("Bind a private project group in Telegram Control before linking this Herdr agent.")
    reason = "Several private groups match." if matches else "No private group matches this workspace."
    raise StoreError(f"{reason} Available groups: {choices}. Choose an exact group name with --group.")


def read_state(store: DurableStore, key: str) -> dict | None:
    row = store.connection.execute(
        "SELECT value FROM controller_state WHERE key = ?", (key,)
    ).fetchone()
    return json.loads(row["value"]) if row is not None else None


def reserve_state(store: DurableStore, key: str, value: dict) -> bool:
    return store.connection.execute(
        "INSERT INTO controller_state (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO NOTHING",
        (key, json.dumps(value), time.time()),
    ).rowcount == 1


def write_state(store: DurableStore, key: str, value: dict) -> None:
    store.connection.execute(
        "UPDATE controller_state SET value = ?, updated_at = ? WHERE key = ?",
        (json.dumps(value), time.time(), key),
    )


def find_linked_topic(store: DurableStore, terminal: Terminal) -> SurfaceBinding | None:
    rows = store.connection.execute(
        """
        SELECT binding_id FROM surface_bindings
        WHERE target_type = ? AND target_id = ? AND state = 'active'
        LIMIT 2
        """,
        (TARGET_TYPE, terminal.target_id),
    ).fetchall()
    if len(rows) > 1:
        raise StoreError("More than one Telegram topic is linked to this Herdr agent.")
    return store.resolve_surface_binding_by_id(rows[0]["binding_id"]) if rows else None


TOPIC_NAME_LIMIT = 128


def topic_name(title: str) -> str:
    """Fold whitespace to single spaces; refuse any other control character.

    Checked before anything is created, queued or recorded, so Telegram and
    the store never see a name the other would refuse.
    """
    name = " ".join(title.split())
    if not name or len(name) > TOPIC_NAME_LIMIT:
        raise StoreError("Choose a Telegram topic name of 1 to 128 characters.")
    if any(unicodedata.category(character) == "Cc" for character in name):
        raise StoreError("A Telegram topic name cannot contain a control character.")
    return name


def outbound_topic_name(name: str, peer: str) -> str:
    """Name an outbound peer's topic so it shows, before anyone types, that it only receives posts.

    The suffix names the peer (" · mac, posts only"); the base name is cut to keep
    the whole within Telegram's limit, never the suffix.
    """
    suffix = f" · {peer}, posts only" if peer and len(peer) <= 32 else " · posts only"
    base = name[:TOPIC_NAME_LIMIT - len(suffix)].rstrip()
    return base + suffix


def link_topic(
    store: DurableStore, terminal: Terminal, title: str, group: str | None, *,
    outbound_only: bool = False, default_group: str | None = None, lead_desk: str | None = None,
    notes: list[str] | None = None,
) -> SurfaceBinding:
    name = topic_name(title)
    if outbound_only:
        name = outbound_topic_name(name, terminal.address.partition("/")[0])
    existing = find_linked_topic(store, terminal)
    if existing is not None:
        return existing

    if read_state(store, f"herdr-ending:{terminal.target_id}") is not None:
        raise StoreError("This Herdr session is being torn down.")
    key = f"herdr-topic:{terminal.target_id}"
    state = read_state(store, key)
    if state is not None and state.get("linked"):
        # The old topic was retired by the controller after Telegram deleted it.
        store.connection.execute(
            "DELETE FROM controller_state WHERE key = ? AND value = ?",
            (key, json.dumps(state)),
        )
        state = None
    if state is None:
        # An outbound peer's terminal carries no desk label: it cannot be inspected.
        chat_id = select_group(
            store, terminal.cwd, group, space=terminal.space, default=default_group,
            desk=None if outbound_only else desk_group(terminal), notes=notes,
        )
        token = bridge.read_token()
        chat = bridge.api_call(token, "getChat", chat_id=chat_id)
        if (
            chat.get("type") != "supergroup"
            or not chat.get("is_forum")
            or chat.get("username")
            or chat.get("active_usernames")
        ):
            raise StoreError("Herdr handoffs require a private Telegram forum group.")
        state = {"chat_id": chat_id, "name": name}
        if not reserve_state(store, key, state):
            raise StoreError("Another request is creating this Herdr topic. Try opening the link again shortly.")
        workspace = store.resolve_forum_workspace(chat_id)
        # The icon recorded before the hub cutover deleted this desk's or
        # this name's old topic, if any (topic_icons.py).
        icon = topic_icons.icon_for(
            workspace.display_name if workspace else "", name,
            machine=terminal_machine(terminal.address) or topic_icons.local_machine(), desk=lead_desk,
        )
        try:
            try:
                topic = bridge.api_call(token, "createForumTopic", chat_id=chat_id, name=name, **icon)
            except bridge.BridgeError as exc:
                if not icon or bridge.is_retryable_telegram_error(exc):
                    raise
                # A bot may set only Telegram's topic-icon stickers; never fail a link over an icon.
                topic = bridge.api_call(token, "createForumTopic", chat_id=chat_id, name=name)
        except bridge.BridgeError as exc:
            if not bridge.is_retryable_telegram_error(exc):
                store.connection.execute("DELETE FROM controller_state WHERE key = ?", (key,))
            raise
        thread_id = int(topic["message_thread_id"])
        if thread_id <= 1:
            raise StoreError("Telegram returned an invalid topic ID.")
        state["thread_id"] = thread_id
        write_state(store, key, state)
    if "thread_id" not in state:
        raise StoreError("The previous topic creation has an unknown result. Check the project group before attempting another handoff.")

    chat_id, thread_id = state["chat_id"], state["thread_id"]
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        if store.resolve_forum_workspace(chat_id) is None:
            raise StoreError("This Telegram project group is no longer bound.")
        binding = store.ensure_surface_binding(
            chat_id, "task", state["name"], TARGET_TYPE, terminal.target_id, thread_id
        )
        store.enqueue_api_call(
            f"herdr-topic:{binding.binding_id}:intro",
            "sendMessage",
            {
                "chat_id": chat_id,
                "message_thread_id": thread_id,
                "text": f"Herdr terminal {terminal.address}. " + (
                    "This topic receives photos and voice notes from your running Herdr agent."
                    if outbound_only else
                    "This topic is linked to your running Herdr agent. Send a message or a voice note to continue the conversation."
                ) + (
                    f" It is the lead topic of the desk {lead_desk}: it stays when the session ends, "
                    "and the desk's next lead session takes it over."
                    if lead_desk else ""
                ),
            },
        )
        state["linked"] = True
        write_state(store, key, state)
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return binding


def tear_down_topic(
    store: DurableStore, binding: SurfaceBinding, *, ending_session: bool = False,
) -> None:
    """Revoke the route and queue Telegram deletion as one operation."""
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        updated = store.connection.execute(
            """
            UPDATE surface_bindings SET state = 'revoked', updated_at = ?
            WHERE binding_id = ? AND target_type = ? AND target_id = ? AND state = 'active'
            """,
            (time.time(), binding.binding_id, TARGET_TYPE, binding.target_id),
        )
        if updated.rowcount:
            if ending_session:
                reserve_state(store, f"herdr-ending:{binding.target_id}", {"binding_id": binding.binding_id})
            store.enqueue_api_call(
                f"herdr-topic:{binding.binding_id}:delete",
                "deleteForumTopic",
                {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id},
            )
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise


def close_topic(store: DurableStore, binding: SurfaceBinding) -> bool:
    """Revoke the route, post one closing line and close the topic. History stays.

    Closing is undone with reopenForumTopic and setting the binding active
    again; deleting a topic stays the owner's /teardown.
    """
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        updated = store.connection.execute(
            """
            UPDATE surface_bindings SET state = 'revoked', updated_at = ?
            WHERE binding_id = ? AND target_type = ? AND target_id = ? AND state = 'active'
            """,
            (time.time(), binding.binding_id, TARGET_TYPE, binding.target_id),
        ).rowcount
        if updated and store.resolve_forum_workspace(binding.chat_id) is not None:
            scope = {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id}
            prefix = f"herdr-topic:{binding.binding_id}"
            now = time.time()
            store.enqueue_api_call(
                f"{prefix}:ended", "sendMessage", {**scope, "text": ENDED_TEXT},
                serialize_key=prefix, now=now,
            )
            # Queued a second later so the closing line is claimed first.
            store.enqueue_api_call(
                f"{prefix}:close", "closeForumTopic", scope, serialize_key=prefix, now=now + 1.0,
            )
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return bool(updated)


def unlink_topic(store: DurableStore, terminal: Terminal) -> dict:
    """Close the calling session's own topic. Nothing is deleted, so no confirmation.

    A desk lead's topic is kept: it belongs to the desk, and the desk's next
    lead session takes it over. prune closes it once the desk is gone.
    """
    rows = store.connection.execute(
        "SELECT binding_id FROM surface_bindings WHERE target_type = ? AND target_id = ? AND state = 'active'",
        (TARGET_TYPE, terminal.target_id),
    ).fetchall()
    leads = lead_states(store)
    revoked, kept = [], []
    for row in rows:
        binding = store.resolve_surface_binding_by_id(row["binding_id"])
        if binding is None:
            continue
        if binding.binding_id in leads:
            kept.append(binding.binding_id)
        elif close_topic(store, binding):
            revoked.append(binding.binding_id)
    if kept and not revoked:
        return {
            "unlink": "kept", "revoked": [], "kept": kept,
            "reason": "This is the desk's lead topic; the desk's next lead session takes it over.",
        }
    result = {"unlink": "closed" if revoked else "not linked", "revoked": revoked}
    return {**result, "kept": kept} if kept else result


def lead_states(store: DurableStore) -> dict[int, dict]:
    """Lead bindings by binding id: {"machine", "desk", "lead"} from controller_state."""
    leads = {}
    for row in store.connection.execute(
        "SELECT key, value FROM controller_state WHERE key GLOB ?", (f"{LEAD_STATE}*",)
    ):
        try:
            value = json.loads(row["value"])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("binding_id"), int):
            leads[value["binding_id"]] = value
    return leads


def record_lead(store: DurableStore, terminal: Terminal, binding: SurfaceBinding) -> None:
    value = json.dumps({
        "binding_id": binding.binding_id,
        "machine": terminal_machine(terminal.address),
        "desk": terminal.desk,
        "lead": terminal.name,
    })
    store.connection.execute(
        """
        INSERT INTO controller_state (key, value, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (lead_key(terminal), value, time.time()),
    )


def active_lead_binding(store: DurableStore, terminal: Terminal) -> SurfaceBinding | None:
    state = read_state(store, lead_key(terminal))
    if not state or not isinstance(state.get("binding_id"), int):
        return None
    binding = store.resolve_surface_binding_by_id(state["binding_id"])
    if binding is None or binding.state != "active" or binding.target_type != TARGET_TYPE:
        return None
    return binding


def link_lead_topic(
    store: DurableStore, terminal: Terminal, title: str | None, group: str | None, *,
    default_group: str | None = None, notes: list[str] | None = None,
) -> SurfaceBinding:
    """Find or create the desk lead's topic, keyed by machine and desk, not by process.

    A lead session that already has its desk's topic gets it back. A new lead
    session for the desk takes the topic over from the previous one. A desk
    with no live lead topic gets a new one in the group for its desk, else its
    space (select_group); a topic
    this session linked before becomes the desk's lead topic.
    """
    if not is_lead(terminal):
        raise StoreError("This session is not a desk lead (Herdr label role=lead with a desk).")
    binding = active_lead_binding(store, terminal)
    if binding is not None:
        if binding.target_id != terminal.target_id:
            binding = take_over_lead_topic(store, binding, terminal)
        return binding
    binding = find_linked_topic(store, terminal) or link_topic(
        store, terminal, title or lead_topic_name(terminal), group,
        default_group=default_group, lead_desk=terminal.desk, notes=notes,
    )
    record_lead(store, terminal, binding)
    return binding


def rename_topic(store: DurableStore, terminal: Terminal, title: str, *, lead: bool = False) -> SurfaceBinding:
    """Record the new name and queue editForumTopic for the outbox sender, in one transaction.

    This reads no token and calls no API: the service's own sender, which
    holds the token, makes the edit, in order with the topic's other calls,
    and counts Telegram's TOPIC_NOT_MODIFIED as done. Renaming to the
    current name changes nothing. With `lead`, only the topic recorded as
    the desk's lead topic is renamed, and only by the session holding it: a
    lead topic still held by an earlier lead session is taken over first
    with `link --lead`.
    """
    name = topic_name(title)
    take_over = " Run herdr-telegram link --lead first: it takes over the desk's lead topic."
    if lead:
        if not is_lead(terminal):
            raise StoreError("This session is not a desk lead (Herdr label role=lead with a desk).")
        binding = active_lead_binding(store, terminal)
        if binding is None or binding.target_id != terminal.target_id:
            raise StoreError("This session does not hold the desk's lead topic." + take_over)
    else:
        binding = find_linked_topic(store, terminal)
        if binding is None:
            raise StoreError("No Telegram topic is linked to this session." + (take_over if is_lead(terminal) else ""))
    if binding.display_name == name:
        return binding
    prefix = f"herdr-topic:{binding.binding_id}"

    def queue_edit(_: SurfaceBinding) -> None:
        # Same transaction as the name: the desk's lead record must still
        # name this binding, or a relink moved the lead topic meanwhile.
        if lead and (read_state(store, lead_key(terminal)) or {}).get("binding_id") != binding.binding_id:
            raise StoreError("This session no longer holds the desk's lead topic." + take_over)
        store.enqueue_api_call(
            f"{prefix}:rename:{time.time_ns()}", "editForumTopic",
            {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id, "name": name},
            serialize_key=prefix,
        )

    return store.rename_surface_binding(
        binding.binding_id, binding.chat_id, binding.message_thread_id, binding.display_name, name,
        on_renamed=queue_edit, expected_target_id=binding.target_id,
    )


def take_over_lead_topic(store: DurableStore, binding: SurfaceBinding, terminal: Terminal) -> SurfaceBinding:
    """Move a lead binding to this terminal. The receiver checks both terminals itself.

    `terminal` was inspected by the receiver (locally or through the peer's
    relay). The session holding the topic is checked here too: it may have
    ended, or be an older session of the same desk; a newer lead keeps it.
    """
    if not is_lead(terminal):
        raise StoreError("Only a desk lead session can take over a lead topic.")
    other = find_linked_topic(store, terminal)
    if other is not None and other.binding_id != binding.binding_id:
        raise StoreError(
            f"This session already has the topic {other.display_name!r}. "
            "Run herdr-telegram unlink first, then link again."
        )
    holder = binding.target_id.split(":", 1)[0]
    try:
        previous = linked_terminal(binding)
    except StoreError as exc:
        if str(exc) != STALE_LINK:
            raise StoreError(f"Could not check terminal {holder}, which holds the lead topic. Try again.") from None
        previous = None
    if previous is not None and previous.desk == terminal.desk and previous.role == "lead" and (
        previous.created_ms or 0) > (terminal.created_ms or 0):
        raise StoreError(f"A newer lead session of this desk ({holder}) holds the lead topic.")
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        moved = store.connection.execute(
            """
            UPDATE surface_bindings SET target_id = ?, updated_at = ?
            WHERE binding_id = ? AND target_type = ? AND target_id = ? AND state = 'active'
            """,
            (terminal.target_id, time.time(), binding.binding_id, TARGET_TYPE, binding.target_id),
        ).rowcount
        if not moved:
            raise StoreError("The lead topic changed meanwhile. Try again.")
        marker = hashlib.sha256(terminal.target_id.encode()).hexdigest()[:16]
        store.enqueue_api_call(
            f"herdr-topic:{binding.binding_id}:lead:{marker}",
            "sendMessage",
            {
                "chat_id": binding.chat_id,
                "message_thread_id": binding.message_thread_id,
                "text": f"The desk's lead session is now Herdr terminal {terminal.address}"
                + (f" ({terminal.name})" if terminal.name else "") + ". Messages here go to it.",
            },
        )
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return store.resolve_surface_binding_by_id(binding.binding_id)


def hand_over_topic(store: DurableStore, terminal: Terminal, previous: str) -> SurfaceBinding:
    """Move the lead topic of terminal `previous` (same machine) to this lead session."""
    if not isinstance(previous, str) or not ADDRESS.fullmatch(previous):
        raise StoreError("Name the previous lead's terminal as tN.")
    machine = terminal_machine(terminal.address)
    old_address = f"{machine}/{previous}" if machine else previous
    if old_address == terminal.address:
        raise StoreError("Name the previous lead's terminal, not this one.")
    if not is_lead(terminal):
        raise StoreError("Only a desk lead session can take over a lead topic.")
    rows = store.connection.execute(
        """
        SELECT binding_id FROM surface_bindings
        WHERE target_type = ? AND state = 'active' AND substr(target_id, 1, length(?) + 1) = ? || ':'
        ORDER BY binding_id
        """,
        (TARGET_TYPE, old_address, old_address),
    ).fetchall()
    if not rows:
        raise StoreError(f"No Telegram topic is linked to terminal {old_address}.")
    if len(rows) > 1:
        raise StoreError(f"Terminal {old_address} has more than one topic; link with --lead instead.")
    binding = store.resolve_surface_binding_by_id(rows[0]["binding_id"])
    current = active_lead_binding(store, terminal)
    if current is not None and current.binding_id != binding.binding_id:
        raise StoreError(f"The desk's lead topic is {current.display_name!r}, not the topic of {old_address}.")
    if current is None:
        # Not yet this desk's lead topic: the receiver checks that the session
        # holding it is a live lead of the same desk before moving it.
        try:
            holder = linked_terminal(binding)
        except StoreError as exc:
            if str(exc) == STALE_LINK:
                raise StoreError(
                    f"Terminal {old_address} ended, so it cannot be checked as this desk's lead. "
                    "Link with --lead to open the desk's topic."
                ) from None
            raise
        if holder.role != "lead" or holder.desk != terminal.desk:
            raise StoreError(f"Terminal {old_address} is not a lead of this desk.")
    binding = take_over_lead_topic(store, binding, terminal)
    record_lead(store, terminal, binding)
    return binding


def desk_exists(machine: str, desk: str) -> bool | None:
    """Whether a desk folder still holds DESK.md on its machine; None when it cannot be told."""
    if not machine:
        return (Path(desk) / "DESK.md").is_file()
    peer = relay_configuration().get("peers", {}).get(machine)
    if not isinstance(peer, dict) or peer.get("outbound_only") is True or not peer.get("ssh"):
        return None
    try:
        answer = relay_call(peer["ssh"], {"action": "desk", "desk": desk}, timeout=20)
    except (StoreError, OSError, subprocess.SubprocessError):
        return None
    exists = answer.get("exists")
    return exists if isinstance(exists, bool) else None


def binding_liveness(binding: SurfaceBinding) -> tuple[str, str]:
    """The receiver's own check of a two-way binding: live, gone or unknown.

    Only Herdr's answer that the session ended or changed counts as gone. A
    timeout, an unreachable peer or a missing peer entry leaves the link alone.
    """
    address = binding.target_id.split(":", 1)[0]
    machine, separator, remote = address.partition("/")
    if separator and machine not in relay_configuration().get("peers", {}):
        return "unknown", "peer is not in herdr-relay.json"
    try:
        terminal = peer_terminal(machine, remote) if separator else inspect_terminal(address)
    except StoreError as exc:
        return ("gone", "session ended") if str(exc) == STALE_LINK else ("unknown", str(exc))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        return "unknown", f"check failed ({type(exc).__name__})"
    if terminal.target_id != binding.target_id:
        return "gone", "another session runs in that terminal"
    return "live", "session running"


def last_post(store: DurableStore, binding: SurfaceBinding) -> float:
    row = store.connection.execute(
        "SELECT max(created_at, updated_at) AS at FROM surface_bindings WHERE binding_id = ?",
        (binding.binding_id,),
    ).fetchone()
    latest = float(row["at"] or 0) if row else 0.0
    patterns = [f"{prefix}:{binding.binding_id}:*" for prefix in POST_OPERATIONS]
    row = store.connection.execute(
        "SELECT max(created_at) AS at FROM outbox_messages WHERE "
        + " OR ".join("operation_id GLOB ?" for _ in patterns),
        patterns,
    ).fetchone()
    return max(latest, float(row["at"] or 0))


def prune_topics(
    store: DurableStore, *, address: str | None = None, dry_run: bool = False,
    outbound_idle_days: float = OUTBOUND_IDLE_DAYS, now: float | None = None,
) -> dict:
    """Close the topics of ended sessions, checked here on the receiver.

    The caller's word is never used: each binding is checked against Herdr.
    Outbound-only peers cannot be checked, so their topics close only after
    outbound_idle_days without a post (or when the session unlinks itself).
    """
    machine, separator, remote = (address or "").rpartition("/")
    if address is not None and (
        not ADDRESS.fullmatch(remote) or (separator and not SSH_ALIAS.fullmatch(machine))
    ):
        raise StoreError("Name a Herdr terminal as tN or MACHINE/tN.")
    if outbound_idle_days <= 0:
        raise StoreError("Use a positive number of idle days.")
    now = time.time() if now is None else now
    rows = store.connection.execute(
        """
        SELECT binding_id FROM surface_bindings
        WHERE target_type = ? AND state = 'active'
            AND (? IS NULL OR substr(target_id, 1, length(?) + 1) = ? || ':')
        ORDER BY binding_id
        """,
        (TARGET_TYPE, address, address, address),
    ).fetchall()
    checked, closing = [], []
    leads = lead_states(store)
    for row in rows:
        binding = store.resolve_surface_binding_by_id(row["binding_id"])
        if binding is None:
            continue
        lead = leads.get(binding.binding_id)
        if lead is not None and isinstance(lead.get("desk"), str):
            # A desk's lead topic outlives its sessions; it closes with the desk.
            exists = desk_exists(str(lead.get("machine") or ""), lead["desk"])
            verdict = "gone" if exists is False else "unknown"
            reason = {
                True: "lead topic; the desk exists",
                False: "lead topic; the desk was removed",
                None: "lead topic; the desk could not be checked",
            }[exists]
        elif outbound_topic(binding):
            idle = (now - last_post(store, binding)) / 86400
            verdict = "gone" if idle >= outbound_idle_days else "unknown"
            reason = f"outbound-only; last post {idle:.1f} days ago"
        else:
            verdict, reason = binding_liveness(binding)
        checked.append({
            "binding_id": binding.binding_id,
            "terminal": binding.target_id.split(":", 1)[0],
            "topic": binding.display_name,
            "action": "close" if verdict == "gone" else "keep",
            "reason": reason,
        })
        if verdict == "gone":
            closing.append(binding)
    if dry_run:
        return {"dry_run": True, "would_revoke": [b.binding_id for b in closing], "revoked": [], "bindings": checked}
    revoked = [binding.binding_id for binding in closing if close_topic(store, binding)]
    return {"dry_run": False, "revoked": revoked, "bindings": checked}


def retire_topics(
    store: DurableStore, icons: Path, *, dry_run: bool, machine: str | None = None,
) -> dict:
    """Hub cutover only: delete every topic this receiver knows, keeping a record of their icons.

    The dry run writes the icon record (topic_icons.py) and lists every topic
    with its icon. The real run refuses unless that record exists and covers
    every topic still here, then revokes their bindings and queues
    deleteForumTopic for each. It is never run by install or by any other command.
    """
    machine = machine or topic_icons.local_machine()
    topics = topic_icons.collect_topics(store, machine=machine, spaces=space_groups())
    listing = [
        {key: topic.get(key) for key in (
            "group", "thread_id", "name", "kind", "machine", "desk", "space",
            "icon_custom_emoji_id", "icon_color", "icon_known",
        )}
        for topic in topics
    ]
    if dry_run:
        topic_icons.write_record(icons, topics, machine=machine)
        return {"dry_run": True, "icons": str(icons), "would_delete": listing}
    record = topic_icons.read_record(icons)
    if record is None:
        raise StoreError(f"No icon record at {icons}. Run retire-topics --dry-run first.")
    recorded = {(t.get("chat_id"), t.get("thread_id")) for t in record["topics"] if isinstance(t, dict)}
    missing = [t for t in topics if (t["chat_id"], t["thread_id"]) not in recorded]
    if missing:
        raise StoreError(
            f"{len(missing)} topic(s) appeared since the icon record was written. Run retire-topics --dry-run again."
        )
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        for topic in topics:
            store.connection.execute(
                "UPDATE surface_bindings SET state = 'revoked', updated_at = ? "
                "WHERE chat_id = ? AND message_thread_id = ? AND state = 'active'",
                (time.time(), topic["chat_id"], topic["thread_id"]),
            )
            store.enqueue_api_call(
                f"retire-topic:{topic['chat_id']}:{topic['thread_id']}", "deleteForumTopic",
                {"chat_id": topic["chat_id"], "message_thread_id": topic["thread_id"]},
            )
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return {"dry_run": False, "icons": str(icons), "deleted": listing}


def preview_topic_teardown(store: DurableStore, terminal: Terminal) -> dict:
    binding = find_linked_topic(store, terminal)
    if binding is None:
        raise StoreError("This Herdr agent has no active Telegram topic.")
    return {
        "topic": binding.display_name,
        "url": detached_worker.telegram_topic_url(binding),
        "confirmation_id": binding.binding_id,
    }


def confirm_topic_teardown(
    store: DurableStore, terminal: Terminal, binding_id: int, *, ending_session: bool = False,
) -> str:
    binding = store.resolve_surface_binding_by_id(binding_id)
    operation = f"herdr-topic:{binding_id}:delete"
    if binding is None:
        # A repeated confirmation can check the same operation after revocation.
        previous = store.connection.execute(
            """
            SELECT 1 FROM surface_bindings
            WHERE binding_id = ? AND target_type = ? AND target_id = ? AND state = 'revoked'
            """,
            (binding_id, TARGET_TYPE, terminal.target_id),
        ).fetchone()
        state = store.outbox_operation_state(operation) if previous is not None else None
        if state is not None and (
            not ending_session or read_state(store, f"herdr-ending:{terminal.target_id}") == {"binding_id": binding_id}
        ):
            return state
    if (
        binding is None or binding.target_type != TARGET_TYPE
        or binding.target_id != terminal.target_id
    ):
        raise StoreError("That confirmation is for a different or inactive topic.")
    if store.resolve_forum_workspace(binding.chat_id) is None:
        raise StoreError("The linked Telegram group is no longer bound.")
    tear_down_topic(store, binding, ending_session=ending_session)
    if ending_session and read_state(store, f"herdr-ending:{terminal.target_id}") != {"binding_id": binding_id}:
        raise StoreError("The Telegram topic changed before session teardown.")
    state = store.outbox_operation_state(operation)
    if state is None:
        raise StoreError("The Telegram topic changed before deletion was queued.")
    return state


def receive_typed_input(store: DurableStore, job_id: int, message: dict) -> None:
    text = (message.get("text") or "").strip()
    if not text or text.startswith("/") or not message.get("message_id"):
        return
    chat_id = (message.get("chat") or {}).get("id")
    thread_id = bridge.forum_message_thread_id(message)
    if chat_id is None or thread_id is None:
        return
    binding = store.resolve_surface_binding(chat_id, thread_id)
    if binding is None or binding.target_type != TARGET_TYPE or outbound_topic(binding):
        return
    root = store.resolve_surface_binding(chat_id, None)
    if (root and root.target_type == "controller" and root.target_id == "control"
            and store.resolve_forum_workspace(chat_id)):
        queue_text_receipt(store, binding, job_id, message["message_id"])


def queue_text_receipt(store: DurableStore, binding: SurfaceBinding, job_id: int, message_id: int) -> None:
    store.enqueue_api_call(
        f"herdr-turn:{job_id}:receipt", "sendMessage",
        {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id,
         "reply_parameters": {"message_id": message_id, "allow_sending_without_reply": True},
         "text": "Received. Queued for delivery to Herdr."},
    )


def album_follow_up(store: DurableStore, binding: SurfaceBinding, job_id: int, album: str) -> bool:
    """Whether this album image only adds to a turn the agent already has open.

    Telegram sends an album as one message per image. The image that carries
    the reply ticket is the first one actually delivered, not the first one
    seen: an image that was refused as busy, or one that arrives after the
    album's reply was sent, opens a turn of its own. Call it once per image,
    before its delivery.
    """
    key = f"herdr-album:{binding.binding_id}:{album}"
    owner = read_state(store, key)
    turn = read_state(store, f"herdr-turn:{owner['job_id']}") if owner else None
    # The answer can still be sent while this image is on its way, which is
    # why a follow-up carries a ticket of its own as well.
    if turn and turn.get("delivery_status") and not turn.get("reply_queued"):
        return True
    reserve_state(store, key, {"job_id": job_id})
    write_state(store, key, {"job_id": job_id})
    return False


def forward_input(
    store: DurableStore,
    binding: SurfaceBinding,
    job_id: int,
    message_id: int,
    text: str,
    *,
    voice: bool,
    album_follow_up: bool = False,
) -> str:
    """Send one Telegram message to the linked agent, once.

    An album is several Telegram messages but one request: its first image
    carries the reply ticket, and each `album_follow_up` adds its image and owes no reply. Its own ticket
    is for the case where the answer went out before the image arrived.
    """
    key = f"herdr-turn:{job_id}"
    previous = read_state(store, key)
    if previous is not None:
        if previous.get("delivery_status"):
            return previous["delivery_status"]
        raise StoreError("Delivery to Herdr is unconfirmed. Check the pane before sending again.")
    if (
        store.resolve_surface_binding_by_id(binding.binding_id) != binding
        or store.resolve_forum_workspace(binding.chat_id) is None
    ):
        raise StoreError(STALE_LINK)
    terminal = linked_terminal(binding)
    if terminal.status not in DELIVERABLE_STATUSES:
        raise HerdrBusy(f"The Herdr agent is not ready for input ({terminal.status or 'unknown'}).")
    nonce = secrets.token_hex(16)
    state = {
        "binding_id": binding.binding_id,
        "nonce": nonce,
        "voice": voice,
        "message_id": message_id,
        "created_at": time.time(),
        **({"album_follow_up": True} if album_follow_up else {}),
    }
    if not reserve_state(store, key, state):
        raise StoreError("Delivery to Herdr is unconfirmed. Check the pane before sending again.")
    machine, separator, address = terminal.address.partition("/")
    peer = relay_configuration()["peers"][machine] if separator else None
    script = peer["script"] if peer else str(SCRIPT)
    command = shlex.join(["/usr/bin/python3", script, "reply", f"{job_id}:{nonce}"])
    audio_instruction = (
        "This voice turn already includes one spoken reply."
        if voice else
        f"For a requested spoken answer, use {command}:voice instead."
    )
    prompt = (
        f"{text}\n\n[Telegram Control handoff]\n"
        "This image belongs to the Telegram album you were just sent another image of. "
        "Answer once for the whole album, with the reply command given with that earlier image. "
        f"Only if you have already used that command, run {command} with your reply on stdin instead."
    ) if album_follow_up else (
        f"{text}\n\n[Telegram Control handoff]\n"
        "The user sent this from the Telegram topic linked to your Herdr session. "
        "When you finish this request (or need the user's answer), use your terminal tool to "
        f"run {command} and pass your final user-facing reply on stdin. "
        f"{audio_instruction} Pass the actual answer to the reply command once. "
        "A separate voice post or a delivery announcement would duplicate the response. "
        "Then give the same reply normally here. Never include the reply command or ticket in your answer. "
        "The reply command is scoped to this particular message."
    )
    try:
        if peer:
            result = relay_call(peer["ssh"], {
                "action": "deliver",
                "address": address,
                "target_id": terminal.target_id.split("/", 1)[1],
                "prompt": prompt,
            })
            if result.get("delivery") != "sent":
                raise StoreError("Delivery to Herdr is unconfirmed. Check the pane before sending again.")
        else:
            result = deliver_prompt(terminal, prompt)
    except HerdrBusy:
        # Nothing reached the pane, so release the turn for the next attempt.
        store.connection.execute("DELETE FROM controller_state WHERE key = ?", (key,))
        raise
    except StoreError as exc:
        # The relay flattens errors to text; recognise the peer's busy refusal.
        if peer and "not ready for input" in str(exc):
            store.connection.execute("DELETE FROM controller_state WHERE key = ?", (key,))
            raise HerdrBusy(str(exc)) from None
        raise

    if result.get("started") is True:
        status = "Delivered. Herdr is working…"
    elif result.get("status") == "working":
        status = "Delivered. Herdr was already working when your message arrived."
    else:
        status = "Delivered to Herdr. Waiting for the agent’s reply…"
    # Update only delivery evidence. A fast reply may already have consumed its ticket.
    store.connection.execute(
        "UPDATE controller_state SET value = json_set(value, '$.delivery_status', ?) WHERE key = ?",
        (status, key),
    )
    return status


def deliver_prompt(terminal: Terminal, prompt: str) -> dict:
    if terminal.status not in DELIVERABLE_STATUSES:
        raise HerdrBusy(f"The Herdr agent is not ready for input ({terminal.status or 'unknown'}).")
    args = ["send"]
    if terminal.status == "idle":
        args += ["--if", "idle"]
    return hc(*args, terminal.address, prompt, timeout=85)


def queue_reply(
    store: DurableStore, ticket: str, text: str, terminal: Terminal, *, ask_refs: object = None,
) -> None:
    spoken = ticket.endswith(":voice")
    match = TICKET.fullmatch(ticket.removesuffix(":voice"))
    if match is None:
        raise StoreError("This Telegram reply ticket is invalid.")
    job_id, nonce = match.groups()
    state = read_state(store, f"herdr-turn:{job_id}")
    if state is None or not secrets.compare_digest(nonce, state["nonce"]):
        raise StoreError("This Telegram reply ticket is invalid.")
    binding = store.resolve_surface_binding_by_id(state["binding_id"])
    if (
        binding is None or binding.state != "active" or binding.target_type != TARGET_TYPE
        or binding.target_id != terminal.target_id
        or store.resolve_forum_workspace(binding.chat_id) is None
    ):
        raise StoreError(STALE_LINK)
    if time.time() > state["created_at"] + 24 * 60 * 60:
        raise StoreError("This Telegram reply ticket expired.")
    prefix = f"herdr-turn:{job_id}:reply"
    if state.get("reply_queued") or store.outbox_operation_state(f"{prefix}:text:0") is not None:
        return
    scope = {
        "chat_id": binding.chat_id,
        "message_thread_id": binding.message_thread_id,
        "reply_parameters": {"message_id": state["message_id"], "allow_sending_without_reply": True},
    }
    voice_path = None
    if state["voice"] or spoken:
        config = store.voice_configuration()
        try:
            voice_path = voice_responses.synthesize_voice(
                text,
                f"herdr-{job_id}-{hashlib.sha256(text.encode()).hexdigest()[:12]}",
                protected_paths=store.pending_voice_file_paths(),
                voice_name=config.voice_name,
                rate=config.rate,
            )
        except (OSError, subprocess.SubprocessError, voice_responses.VoiceResponseError):
            text += "\n\nVoice playback was unavailable for this reply."
    text = desk_ask_links.append_links(text, ask_refs)
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        if store.resolve_surface_binding_by_id(binding.binding_id) != binding:
            raise StoreError(STALE_LINK)
        state = read_state(store, f"herdr-turn:{job_id}")
        if not state.get("reply_queued") and store.outbox_operation_state(f"{prefix}:text:0") is None:
            edit_receipt = store.outbox_operation_state(f"herdr-turn:{job_id}:receipt")
            state["reply_queued"] = True
            write_state(store, f"herdr-turn:{job_id}", state)
            chunks = telegram_formatting.render_plain_chunks(text, speaker="", limit=3800)
            for index, chunk in enumerate(chunks):
                if index == 0 and edit_receipt:
                    store.stage_herdr_receipt_edit(int(job_id), HerdrReceiptStage.ANSWERED, {"text": chunk.text})
                    continue
                params = dict(scope)
                chunk.add_to_params(params)
                store.enqueue_api_call(f"{prefix}:text:{index}", "sendMessage", params, serialize_key=prefix)
            if voice_path is not None:
                store.enqueue_api_call(
                    f"{prefix}:voice",
                    "sendVoice",
                    {**scope, "__voice_file_path": str(voice_path)},
                    serialize_key=prefix,
                )
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise


def require_standalone_key(store: DurableStore, binding: SurfaceBinding, key: str) -> None:
    # A standalone post has no turn identity. Never guess which concurrent
    # prompt it belongs to or let it bypass the turn's reply deduplication.
    if not key.startswith("standalone-") and store.connection.execute(
        """
        SELECT 1 FROM controller_state AS turn
        WHERE turn.key GLOB 'herdr-turn:[0-9]*'
            AND json_extract(turn.value, '$.binding_id') = ?
            AND json_extract(turn.value, '$.created_at') >= ?
            AND coalesce(json_extract(turn.value, '$.reply_queued'), 0) = 0
            AND coalesce(json_extract(turn.value, '$.album_follow_up'), 0) = 0
            AND NOT EXISTS (
                SELECT 1 FROM outbox_messages WHERE operation_id = turn.key || ':reply:text:0'
            )
        LIMIT 1
        """,
        (binding.binding_id, time.time() - 24 * 60 * 60),
    ).fetchone():
        raise StoreError(
            "This topic has an open Telegram turn. Use its reply command with the actual "
            "answer on stdin (append :voice to its ticket for audio). For an independent "
            "message requested directly in Herdr, use a key starting with standalone-."
        )


def standalone_topic(store: DurableStore, terminal: Terminal) -> SurfaceBinding:
    binding = find_linked_topic(store, terminal)
    if binding is None or store.resolve_forum_workspace(binding.chat_id) is None:
        raise StoreError("Link this Herdr agent to a Telegram topic first.")
    return binding


def delivery_result(store: DurableStore, binding: SurfaceBinding, kind: str, operations: list[str]) -> dict:
    rows = [
        store.connection.execute(
            "SELECT state, telegram_result_json, last_error FROM outbox_messages WHERE operation_id = ?",
            (operation,),
        ).fetchone()
        for operation in operations
    ]
    states = [str(row["state"]) for row in rows]
    state = next((name for name in ("dead", "leased", "queued") if name in states), "sent")
    url = detached_worker.telegram_topic_url(binding)
    result = {kind: state, "url": url}
    if state == "sent" and rows[0]["telegram_result_json"]:
        message = json.loads(rows[0]["telegram_result_json"])
        if url and isinstance(message, dict) and isinstance(message.get("message_id"), int):
            result["message_url"] = f"{url}/{message['message_id']}"
    elif state == "dead":
        result["error"] = next((str(row["last_error"]) for row in rows if row["last_error"]), "Delivery failed.")
    return result


def queue_text(
    store: DurableStore, terminal: Terminal, key: str, text: str, *, ask_refs: object = None,
) -> dict:
    if not isinstance(key, str) or not MESSAGE_KEY.fullmatch(key):
        raise StoreError("Use a lowercase text key of up to 64 letters, digits or hyphens.")
    if not isinstance(text, str) or not text or len(text) > TEXT_LIMIT:
        raise StoreError("Pass 1 to 40,000 characters of message text on stdin.")
    linked_text = desk_ask_links.append_links(text, ask_refs)
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        binding = standalone_topic(store, terminal)
        prefix = f"herdr-text:{binding.binding_id}:{key}"
        operations = [
            row["operation_id"] for row in store.connection.execute(
                "SELECT operation_id FROM outbox_messages WHERE operation_id GLOB ? ORDER BY message_id",
                (f"{prefix}:[0-9]*",),
            )
        ]
        if not operations:
            require_standalone_key(store, binding, key)
            for index, chunk in enumerate(telegram_formatting.render_plain_chunks(linked_text, speaker="", limit=3800)):
                params = {"chat_id": binding.chat_id, "message_thread_id": binding.message_thread_id}
                chunk.add_to_params(params)
                operations.append(f"{prefix}:{index}")
                store.enqueue_api_call(operations[-1], "sendMessage", params, serialize_key=prefix)
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return {**delivery_result(store, binding, "text", operations), "parts": len(operations)}


def queue_question(store: DurableStore, terminal: Terminal, key: str, question: str, options: list) -> dict:
    if not isinstance(key, str) or not MESSAGE_KEY.fullmatch(key):
        raise StoreError("Use a lowercase question key of up to 64 letters, digits or hyphens.")
    question = question.strip() if isinstance(question, str) else ""
    if not question or len(question) > QUESTION_LIMIT:
        raise StoreError("Pass a question of 1 to 3,500 characters on stdin.")
    labels = [option.strip() if isinstance(option, str) else "" for option in options or []]
    if not 2 <= len(labels) <= 5:
        raise StoreError("A question needs 2 to 5 options.")
    if len(set(labels)) != len(labels):
        raise StoreError("Question options must be distinct.")
    if any(not label or len(label) > 64 or any(ord(c) < 32 or ord(c) == 127 for c in label) for label in labels):
        raise StoreError("Each option must be 1 to 64 plain-text characters.")
    owner = bridge.load_config()
    owner_id = int(owner.get("owner_user_id") or owner["chat_id"])
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        binding = standalone_topic(store, terminal)
        if terminal.status == "outbound-only" or outbound_topic(binding):
            raise StoreError(
                "Telegram cannot reach this Herdr host to deliver an answer. "
                "Ask in Herdr, or post the question with the text command."
            )
        operation = f"herdr-ask:{binding.binding_id}:{key}"
        if store.outbox_operation_state(operation) is None:
            keyboard = []
            for index, label in enumerate(labels):
                action = store.create_callback_action(
                    f"{operation}:{index}", "herdr_choice",
                    {"binding_id": binding.binding_id, "key": key, "question": question, "choice": label},
                    binding.chat_id, owner_id, message_thread_id=binding.message_thread_id,
                    ttl_seconds=7 * 24 * 60 * 60,
                )
                keyboard.append([{"text": label, "callback_data": f"a:{action.token}"}])
            store.enqueue_api_call(operation, "sendMessage", {
                "chat_id": binding.chat_id,
                "message_thread_id": binding.message_thread_id,
                "text": question,
                "reply_markup": {"inline_keyboard": keyboard},
            })
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return delivery_result(store, binding, "ask", [operation])


def answer_question(store: DurableStore, binding: SurfaceBinding, payload: dict, job_id: int, message_id: int) -> str:
    """Deliver a tapped answer into the asking pane as a new Telegram turn."""
    if payload.get("binding_id") != binding.binding_id or binding.target_type != TARGET_TYPE:
        raise StoreError(STALE_LINK)
    store.connection.execute(
        "UPDATE callback_actions SET state = 'expired', updated_at = ? "
        "WHERE operation_id GLOB ? AND state = 'active'",
        (time.time(), f"herdr-ask:{binding.binding_id}:{payload['key']}:[0-9]*"),
    )
    text = (
        "The user answered the question you asked with a Telegram button.\n"
        f"Question: {payload['question']}\n"
        f"User's answer: {payload['choice']}"
    )
    return forward_input(store, binding, job_id, message_id, text, voice=False)


def queue_voice(store: DurableStore, terminal: Terminal, key: str, text: str) -> str:
    if not MESSAGE_KEY.fullmatch(key):
        raise StoreError("Use a lowercase voice key of up to 64 letters, digits or hyphens.")
    if not text or len(text) > voice_responses.MAX_SPEECH_CHARACTERS:
        raise StoreError("Pass 1 to 3,500 characters of voice text on stdin.")
    binding = standalone_topic(store, terminal)
    operation = f"herdr-voice:{binding.binding_id}:{key}"
    state = store.outbox_operation_state(operation)
    if state is not None:
        return state
    require_standalone_key(store, binding, key)
    config = store.voice_configuration()
    audio_key = hashlib.sha256(operation.encode()).hexdigest()[:32]
    voice_path = voice_responses.synthesize_voice(
        text,
        audio_key,
        protected_paths=store.pending_voice_file_paths(),
        voice_name=config.voice_name,
        rate=config.rate,
    )
    with store.connection:
        if store.resolve_surface_binding_by_id(binding.binding_id) != binding:
            raise StoreError(STALE_LINK)
        store.enqueue_api_call(operation, "sendVoice", {
            "chat_id": binding.chat_id,
            "message_thread_id": binding.message_thread_id,
            "__voice_file_path": str(voice_path),
        })
    return store.outbox_operation_state(operation) or "queued"


def decode_photo(encoded: object) -> bytes:
    """The PNG or JPEG bytes of a relayed image, or a refusal."""
    if not isinstance(encoded, str) or not 0 < len(encoded) <= PHOTO_BASE64_LIMIT:
        raise StoreError("The image must be between 1 byte and 10 MB.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise StoreError("The photo upload is invalid.") from None
    if not 0 < len(data) <= herdr_photos.MAX_BYTES:
        raise StoreError("The image must be between 1 byte and 10 MB.")
    herdr_photos.photo_type(data)
    return data


def stage_inbound_image(data: bytes) -> str:
    """Keep the image on this host; the path is what the agent here is told to read."""
    return str(herdr_photos.stage_inbound_photo(
        helper_paths.CONFIG_DIR, hashlib.sha256(data).hexdigest(), data,
    ))


def session_image_path(binding: SurfaceBinding, image: Path) -> str:
    """Put a downloaded Telegram image on the host of the linked session; return its path there."""
    data = herdr_photos.read_photo(image)
    machine, separator, _ = binding.target_id.split(":", 1)[0].partition("/")
    if not separator:
        return stage_inbound_image(data)
    peer = relay_configuration().get("peers", {}).get(machine)
    if peer is None:
        raise StoreError(STALE_LINK)
    result = relay_call(peer["ssh"], {"action": "stage-image", "image": base64.b64encode(data).decode("ascii")})
    path = result.get("path")
    if not isinstance(path, str) or not path.startswith("/"):
        raise StoreError("The Herdr relay did not store the image.")
    return path


def photo_request(file: Path, caption: str, key: str | None) -> dict:
    return {
        "action": "photo",
        "image": base64.b64encode(herdr_photos.read_photo(file)).decode("ascii"),
        "caption": caption,
        "key": key,
    }


def queue_photo(store: DurableStore, terminal: Terminal, request: dict) -> dict:
    caption = request.get("caption", "")
    key = request.get("key")
    if not isinstance(caption, str) or len(caption.encode("utf-16-le")) > 2048:
        raise StoreError("Use a photo caption of up to 1,024 characters.")
    if key is not None and (not isinstance(key, str) or not MESSAGE_KEY.fullmatch(key)):
        raise StoreError("Use a lowercase photo key of up to 64 letters, digits or hyphens.")
    data = decode_photo(request.get("image"))
    if key is None:
        key = hashlib.sha256(caption.encode() + b"\0" + data).hexdigest()

    staged = None
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        binding = standalone_topic(store, terminal)
        prefix = f"herdr-photo:{binding.binding_id}"
        operation = f"{prefix}:{key}"
        if store.outbox_operation_state(operation) is None:
            staged = herdr_photos.stage_photo(
                store.path, hashlib.sha256(operation.encode()).hexdigest(), data,
            )
            store.enqueue_api_call(operation, "sendPhoto", {
                "chat_id": binding.chat_id,
                "message_thread_id": binding.message_thread_id,
                "__photo_file_path": str(staged),
                **({"caption": caption} if caption else {}),
            }, serialize_key=prefix)
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        if staged is not None:
            herdr_photos.remove_staged_photo(store.path, str(staged))
        raise

    return delivery_result(store, binding, "photo", [operation])


def handle_action(
    store: DurableStore, terminal: Terminal, request: dict, *, outbound_only: bool = False,
    default_group: str | None = None,
) -> dict:
    """`default_group` comes from the receiver's peer config, never from the request."""
    action = request["action"]
    if action == "link":
        if outbound_only and request.get("lead"):
            raise StoreError(
                "Lead topics need a host the receiver can check; this outbound-only session can only post."
            )
        notes: list[str] = []
        # The desk labels come from the receiver's own inspect, never from the request.
        if is_lead(terminal) and not outbound_only:
            binding = link_lead_topic(
                store, terminal, request.get("name"), request.get("group"), default_group=default_group,
                notes=notes,
            )
            result = {"topic": binding.display_name, "url": detached_worker.telegram_topic_url(binding), "lead": True}
        else:
            if request.get("lead"):
                raise StoreError("This session is not a desk lead (Herdr label role=lead with a desk).")
            binding = link_topic(
                store, terminal, request["name"], request.get("group"),
                outbound_only=outbound_only, default_group=default_group, notes=notes,
            )
            result = {"topic": binding.display_name, "url": detached_worker.telegram_topic_url(binding)}
        if notes:
            result["group_note"] = " ".join(notes)
        return result
    if action == "handover":
        if outbound_only:
            raise StoreError("Lead topics need a host the receiver can check.")
        binding = hand_over_topic(store, terminal, request.get("previous"))
        return {
            "topic": binding.display_name, "url": detached_worker.telegram_topic_url(binding),
            "lead": True, "handover": "moved",
        }
    if action == "rename":
        if outbound_only:
            raise StoreError("This outbound-only session can only post; rename its topic in Telegram.")
        binding = rename_topic(store, terminal, request.get("name") or "", lead=bool(request.get("lead")))
        return {"topic": binding.display_name, "url": detached_worker.telegram_topic_url(binding), "rename": "done"}
    if action == "reply":
        answer = request["text"]
        if not answer or len(answer) > 40_000:
            raise StoreError("Pass 1 to 40,000 characters of reply text on stdin.")
        queue_reply(store, request["ticket"], answer, terminal, ask_refs=request.get("ask_refs"))
        return {"reply": "queued"}
    if action == "voice":
        return {"voice": queue_voice(store, terminal, request["key"], request["text"])}
    if action == "photo":
        return queue_photo(store, terminal, request)
    if action == "text":
        return queue_text(store, terminal, request["key"], request["text"], ask_refs=request.get("ask_refs"))
    if action == "ask":
        return queue_question(store, terminal, request["key"], request["text"], request["options"])
    if action == "unlink":
        return unlink_topic(store, terminal)
    if action not in {"teardown", "end-session"}:
        raise StoreError("Unsupported Herdr action.")
    if outbound_only and action == "end-session":
        chat_id = select_group(
            store, terminal.cwd, request["group"], space=terminal.space, default=default_group,
        )
        # Include revoked bindings so a confirmed, queued delete can be checked again.
        scope = store.connection.execute(
            "SELECT 1 FROM surface_bindings WHERE target_type = ? AND target_id = ? AND chat_id = ? "
            "AND ((? IS NULL AND state = 'active') OR binding_id = ?)",
            (TARGET_TYPE, terminal.target_id, chat_id, request.get("confirm"), request.get("confirm")),
        ).fetchone()
        if scope is None:
            raise StoreError("The session has no matching topic in this outbound peer’s configured group.")
    confirmation = request.get("confirm")
    if confirmation is None:
        return preview_topic_teardown(store, terminal)
    state = confirm_topic_teardown(store, terminal, confirmation, ending_session=action == "end-session")
    deadline = time.monotonic() + 8
    while state in {"queued", "leased"} and time.monotonic() < deadline:
        time.sleep(0.25)
        state = store.outbox_operation_state(f"herdr-topic:{confirmation}:delete")
    return {"deletion": state}


def finish_session_teardown(terminal: Terminal, deletion: dict) -> dict:
    if deletion.get("deletion") != "sent":
        return {**deletion, "session": "still running"}
    # The reply came from the receiver. Only the originating local agent can end itself.
    current = inspect_terminal(terminal.address, from_agent=True)
    if current.target_id != terminal.target_id:
        raise StoreError(STALE_LINK)
    ended = hc("kill", terminal.address)
    if ended.get("state") != "finished" or ended.get("reason") != "killed":
        raise StoreError("Topic deleted. Herdr has not confirmed the session ended.")
    return {**deletion, "session": "ended"}


def outbound_terminal(
    peer: str, request: dict, group: str | None, groups: object = None,
) -> Terminal:
    # The forced SSH command identifies the peer. Its local launcher checks
    # agent identity before sending. The receiver scopes posts to that exact
    # agent's binding and new links to the group configured for this key, or
    # to a group on the key's `groups` allow-list. The receiver cannot inspect
    # an outbound peer, so a claimed space counts only when its mapped group is
    # on that list.
    action, address, identity = request["action"], request["address"], request.get("target_id")
    if action not in {"link", "photo", "voice", "text", "unlink", "end-session"}:
        raise StoreError(
            "This outbound Herdr relay supports linking, posting text and media, unlinking, "
            "and confirmed session teardown."
        )
    if (
        not isinstance(address, str) or not ADDRESS.fullmatch(address)
        or not isinstance(identity, str) or not re.fullmatch(rf"{address}:[a-f0-9]{{64}}", identity)
    ):
        raise StoreError(STALE_LINK)
    allowed = [group] if group else []
    if isinstance(groups, list):
        allowed += [name for name in groups if isinstance(name, str) and name.strip()]
    allowed_names = {name.casefold() for name in allowed}
    space = None
    if action in {"link", "end-session"}:
        requested_group = request.get("group")
        if not group or (
            requested_group is not None
            and (not isinstance(requested_group, str) or requested_group.casefold() not in allowed_names)
        ):
            raise StoreError("Choose the Telegram group configured for this outbound Herdr peer.")
        claimed = space_name(request.get("space"))
        mapped = mapped_group(claimed)
        if requested_group is None and mapped and mapped.casefold() in allowed_names:
            # select_group tries the mapped group, then the peer's group.
            space, request["group"] = claimed, None
        elif requested_group is None:
            request["group"] = group
    return Terminal(f"{peer}/{address}", f"{peer}/{identity}", Path("/"), "outbound-only", space)


def read_relay_request(size_limit: int) -> tuple[dict, int]:
    """The request JSON and its size.

    `watch` keeps stdin open for answers, so the first line is parsed before
    waiting for EOF; any other request is read to EOF exactly as before.
    """
    stream = sys.stdin.buffer if hasattr(sys.stdin, "buffer") else None
    if stream is not None:
        first = stream.readline(size_limit + 1)
        try:
            peek = json.loads(first)
        except ValueError:
            peek = None
        if isinstance(peek, dict) and peek.get("action") == "watch":
            return peek, len(first)
        raw = (first + stream.read(size_limit + 1 - len(first))).decode()
    else:  # tests pass a StringIO
        raw = sys.stdin.read(size_limit + 1)
    if len(raw) > size_limit:
        raise StoreError("The Herdr relay request exceeds the size limit.")
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise StoreError("The Herdr relay request is invalid.")
    return request, len(raw)


def serve_relay(peer: str | None) -> dict | None:
    """One relay request through the dedicated SSH command.

    `peer is None` is the peer side (the receiver's key calls in): only the
    PEER_RELAY_ACTIONS are served. Otherwise a peer's key called the receiver.
    Returns None for `watch`, which has already streamed its output.
    """
    # No bot machine may reach a Mac bot's sessions, whatever key it holds.
    mac_bot.refuse_relay()
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "telegram-control":
        raise StoreError("The Herdr relay requires its dedicated SSH command.")
    request, size = read_relay_request(RELAY_TEXT_LIMIT + PHOTO_BASE64_LIMIT)
    if peer is not None:
        return serve_peer_request(peer, request, size=size)
    action = request.get("action")
    if action != "stage-image" and size > RELAY_TEXT_LIMIT:
        raise StoreError("The Herdr relay request exceeds the size limit.")
    if action not in PEER_RELAY_ACTIONS:
        raise StoreError(f"This Herdr peer's relay supports only: {', '.join(PEER_RELAY_ACTIONS)}.")
    if action == "stage-image":
        # The receiver hands over an image its user sent to a session here.
        return {"path": stage_inbound_image(decode_photo(request.get("image")))}
    if action == "watch":
        sys.stdout.flush()
        serve_watch(LineChannel(sys.stdin.fileno(), sys.stdout.fileno()))
        return None
    if action == "answer":
        return {"answer": store_answer(request.get("id"), request.get("result"))}
    if action == "desk":
        # The receiver asks whether a lead topic's desk still exists. Only
        # the folder's DESK.md is looked at; nothing else is read or returned.
        desk = desk_path(request.get("desk"))
        if desk is None:
            raise StoreError("Name a desk as an absolute folder.")
        return {"exists": (Path(desk) / "DESK.md").is_file()}
    terminal = inspect_terminal(request["address"])
    if action == "inspect":
        return {
            "address": terminal.address,
            "target_id": terminal.target_id,
            "cwd": str(terminal.cwd),
            "status": terminal.status,
            "space": terminal.space,
            "desk": terminal.desk,
            "role": terminal.role,
            "name": terminal.name,
            "created_ms": terminal.created_ms,
        }
    if terminal.target_id != request.get("target_id"):
        raise StoreError(STALE_LINK)
    result = deliver_prompt(terminal, request["prompt"])
    return {"delivery": "sent", "started": result.get("started"), "status": result.get("status")}


# Peer actions that name no terminal, by action name: handler(peer, request).
# owner-alert (registered below serve_owner_alert) is one, so an alert from a
# pull peer reaches it through `watch` exactly as a pushed one does.
PEER_REQUEST_HANDLERS: dict = {}


def serve_peer_request(peer: str, request: dict, *, size: int = 0) -> dict:
    """A request from `peer`, pushed over its relay key or pulled by `watch`.

    The peer's name comes from the receiver's side (the forced command's
    --peer, or the configured peer the hub is watching), never from the request.
    """
    action = request.get("action")
    if action in PEER_REQUEST_HANDLERS:
        return PEER_REQUEST_HANDLERS[action](peer, request)
    address = request["address"]
    size = size or len(json.dumps(request))
    if action != "photo" and size > RELAY_TEXT_LIMIT:
        raise StoreError("The Herdr relay request exceeds the size limit.")
    peer_config = relay_configuration().get("peers", {}).get(peer, {})
    outbound_only = peer_config.get("outbound_only") is True
    if outbound_only:
        terminal = outbound_terminal(peer, request, peer_config.get("group"), peer_config.get("groups"))
    else:
        try:
            terminal = peer_terminal(peer, address)
        except StoreError as exc:
            if action != "unlink" or str(exc) != STALE_LINK:
                raise
            # The session already ended: the receiver's own check closes its topic.
            with DurableStore(bridge.CONFIG_DIR / "controller.sqlite3") as store:
                pruned = prune_topics(store, address=f"{peer}/{address}")
            return {"unlink": "closed" if pruned["revoked"] else "not linked", "revoked": pruned["revoked"]}
        if terminal.target_id != f"{peer}/{request['target_id']}":
            raise StoreError(STALE_LINK)
        # The space and desk came from the receiver's own inspect. Without a
        # `desk_groups` entry or a `spaces` map that applies, or from an older
        # peer, the peer's group stands in for --group.
        if action == "link" and not request.get("group") and not routes_by_map(terminal):
            request["group"] = peer_config.get("group")
    with DurableStore(bridge.CONFIG_DIR / "controller.sqlite3") as store:
        return handle_action(
            store, terminal, request, outbound_only=outbound_only,
            default_group=peer_config.get("group"),
        )


def serve_owner_alert(peer: str | None, request: dict) -> dict:
    """A peer's unattended job alerts the owner: one plain message, owner's private chat only."""
    if peer is None:
        raise StoreError("Owner alerts are sent from a peer to the receiver, not the other way.")
    if peer not in relay_configuration().get("peers", {}):
        raise StoreError("This Herdr relay peer is not configured on the receiver.")
    with DurableStore(bridge.CONFIG_DIR / "controller.sqlite3") as store:
        return owner_alert.queue_owner_alert(store, bridge.load_config(), peer, request)


def send_owner_alert(request: dict) -> dict:
    """Deliver through the relay hub (pushed, or spooled for a pull hub), or queue locally on the receiver."""
    if hub_configured():
        return hub_call(request, timeout=40)
    try:
        config = bridge.load_config()
    except bridge.BridgeError:
        raise owner_alert.NotConfigured(
            "Telegram is not configured here: no receiver pairing and no relay hub in herdr-relay.json."
        ) from None
    with DurableStore(bridge.CONFIG_DIR / "controller.sqlite3") as store:
        return owner_alert.queue_owner_alert(store, config, owner_alert.local_source(), request)


# Pushed over a peer's relay key or pulled by `watch`, an alert is served the same way.
PEER_REQUEST_HANDLERS["owner-alert"] = serve_owner_alert


def dispatch_installed_script(script: Path, command: str) -> None:
    """Direct receiver and SSH entry points also follow the stable release link."""
    if os.environ.pop("HERDR_DISPATCHED_SCRIPT", None) == str(script.resolve()):
        return
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    deploy = data / "telegram-control"
    runner = deploy / "app/deploy/herdr-run.py"
    root = script.resolve().parent
    if runner.is_file() and (root == (deploy / "app").resolve() or
                             (root.parent == deploy and root.name.startswith("app-"))):
        os.execv(sys.executable, [sys.executable, str(runner), command, *sys.argv[1:]])


NOT_CONFIGURED = "Telegram is not configured on this host; nothing to do"
EXPLICIT_REFUSAL = (
    "--terminal names another session only for the lead-topic actions "
    "`link --lead --terminal tN`, `rename --lead --terminal tN` and `handover --from tOld --to tNew`."
)


def telegram_configured() -> bool:
    """A hub to relay to (pushed or pulled), or this host's own Telegram Control store."""
    return hub_configured() or (bridge.CONFIG_DIR / "controller.sqlite3").is_file()


def lead_action(args: argparse.Namespace) -> bool:
    return args.command == "handover" or (args.command in {"link", "rename"} and args.lead)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    # Every agent command accepts --terminal so the refusal names the one
    # place it is allowed; main() refuses it for anything but a lead action.
    explicit = argparse.ArgumentParser(add_help=False)
    explicit.add_argument("--terminal", metavar="tN", help=argparse.SUPPRESS)
    link = commands.add_parser("link", help="Create or reopen this Herdr agent's Telegram topic.")
    link.add_argument("--name", help="Topic name. Optional for a desk lead, whose topic is named after it.")
    link.add_argument("--group")
    link.add_argument("--lead", action="store_true",
                      help="Require the desk's lead topic (automatic in a terminal labelled role=lead).")
    link.add_argument("--terminal", metavar="tN",
                      help="With --lead: link the lead topic of this local terminal, not the caller's own.")
    rename = commands.add_parser(
        "rename", help="Rename this Herdr agent's linked Telegram topic (a desk lead's: after its desk).")
    rename.add_argument("--name", help="New topic name. Optional for a desk lead: '<desk> lead'.")
    rename.add_argument("--lead", action="store_true", help="Require the desk's lead topic.")
    rename.add_argument("--terminal", metavar="tN",
                        help="With --lead: rename the lead topic of this local terminal, not the caller's own.")
    handover = commands.add_parser(
        "handover", help="As a desk's new lead, take over the lead topic of the previous lead's terminal.")
    handover.add_argument("--from", dest="previous", required=True, metavar="tN")
    handover.add_argument("--to", dest="terminal", metavar="tN",
                          help="The new lead's local terminal, when not run from that agent.")
    reply = commands.add_parser("reply", parents=[explicit], help="Post the response for one linked Telegram turn.")
    reply.add_argument("ticket")
    voice = commands.add_parser("voice", parents=[explicit], help="Send a voice note to this Herdr agent's linked topic.")
    voice.add_argument("--key", required=True)
    text = commands.add_parser("text", parents=[explicit], help="Send a text message (on stdin) to this Herdr agent's linked topic.")
    text.add_argument("--key", required=True)
    ask = commands.add_parser("ask", parents=[explicit], help="Ask the owner a button question (on stdin); the answer returns to this pane.")
    ask.add_argument("--key", required=True)
    ask.add_argument("--option", action="append", required=True, dest="options", metavar="LABEL")
    photo = commands.add_parser("photo", parents=[explicit], help="Send a PNG or JPEG to this Herdr agent's linked topic.")
    add_photo_arguments(photo)
    teardown = commands.add_parser("teardown", parents=[explicit], help="Preview or confirm removal of this agent's linked Telegram topic.")
    teardown.add_argument("--confirm", type=int, metavar="CONFIRMATION_ID")
    end = commands.add_parser("end-session", parents=[explicit], help="Preview or confirm ending this linked session and deleting its topic.")
    end.add_argument("--confirm", type=int, metavar="CONFIRMATION_ID")
    commands.add_parser("unlink", parents=[explicit], help="Close this agent's linked Telegram topic (history kept).")
    prune = commands.add_parser("prune", help="On the receiver: close the topics of ended Herdr sessions.")
    prune.add_argument("--address", metavar="MACHINE/tN", help="Check only this terminal's bindings.")
    prune.add_argument("--dry-run", action="store_true", help="Report what would close; change nothing.")
    prune.add_argument("--outbound-idle-days", type=float, default=OUTBOUND_IDLE_DAYS,
                       help="Close outbound-only topics after this many days without a post.")
    retire = commands.add_parser(
        "retire-topics",
        help="Hub cutover only, on the old receiver: record every topic's icon, then delete every topic.")
    retire.add_argument("--icons", type=Path, help="Icon record to write (dry run) or require (default: topic-icons.json in the config folder).")
    retire.add_argument("--machine", help="This receiver's machine name, for its own terminals (default: hostname).")
    retire_mode = retire.add_mutually_exclusive_group(required=True)
    retire_mode.add_argument("--dry-run", action="store_true", help="Write the icon record and list every topic; delete nothing.")
    retire_mode.add_argument("--delete", action="store_true", help="Delete every topic listed by the dry run.")
    commands.add_parser(
        "check-groups",
        help="On the receiver: check group maps and the bot's group rights; change nothing.")
    alert = commands.add_parser(
        "alert-owner",
        help="From an unattended job: message only the owner when a watched state changes.",
    )
    owner_alert.add_arguments(alert)
    relay = commands.add_parser("relay", help="Process a request via a dedicated SSH relay key.")
    relay.add_argument("--peer")
    args = parser.parse_args()
    if args.command == "alert-owner":
        return owner_alert.run(args, send_owner_alert)
    try:
        if args.command == "relay":
            result = serve_relay(args.peer)
            if result is not None:  # `watch` has already streamed its output
                print(json.dumps(result))
            return 0
        if args.command == "prune":
            print(json.dumps(run_prune(args)))
            return 0
        if args.command == "retire-topics":
            print(json.dumps(run_retire_topics(args), ensure_ascii=False))
            return 0
        if args.command == "check-groups":
            report = run_check_groups()
            print(json.dumps(report, ensure_ascii=False))
            return 1 if report["problems"] else 0
        if args.terminal is not None and not lead_action(args):
            raise StoreError(EXPLICIT_REFUSAL)
        if lead_action(args) and args.command != "rename" and not telegram_configured():
            # desk renew calls these on every host; without Telegram there is nothing to move.
            print(NOT_CONFIGURED)
            return 0
        if args.terminal is not None:
            # A desk lead topic only: the caller need not be the agent, but the
            # terminal runs as this user, and the receiver still inspects both
            # terminals and checks their desk labels.
            if not ADDRESS.fullmatch(args.terminal):
                raise StoreError("Name the terminal as tN.")
            terminal = inspect_terminal(args.terminal, same_user=True)
        else:
            terminal = inspect_terminal(current_terminal_address(), from_agent=True)
        request = {key: value for key, value in vars(args).items() if key not in {"command", "terminal"}}
        request["action"] = args.command
        if args.command == "link":
            if args.lead and not is_lead(terminal):
                raise StoreError("This session is not a desk lead (Herdr label role=lead with a desk).")
            if not args.name and not is_lead(terminal):
                raise StoreError("Pass --name for the topic.")
            # An older hub requires a name and links an ordinary topic.
            request["name"] = args.name or lead_topic_name(terminal)
        elif args.command == "rename":
            if args.lead and not is_lead(terminal):
                raise StoreError("This session is not a desk lead (Herdr label role=lead with a desk).")
            if not args.name and not is_lead(terminal):
                raise StoreError("Pass --name for the topic.")
            request["name"] = topic_name(args.name or lead_topic_name(terminal))
            # The default name is the lead topic's, so a rename without --name is the lead topic's.
            request["lead"] = bool(args.lead or not args.name)
        elif args.command == "handover" and not is_lead(terminal):
            raise StoreError("Only a desk lead session can take over a lead topic.")
        if args.command in {"reply", "voice", "text", "ask"}:
            request["text"] = sys.stdin.read(TEXT_LIMIT + 1).strip()
        elif args.command == "photo":
            request = photo_request(args.file, args.caption, args.key)
        if hub_configured():
            request.update(address=terminal.address, target_id=terminal.target_id)
            if terminal.space:
                # Older hubs ignore it; a two-way hub reads the space itself.
                request["space"] = terminal.space
            if args.command in {"reply", "text"} and len(request["text"]) <= TEXT_LIMIT:
                refs = desk_ask_links.open_refs(desk_ask_links.mentioned_keys(request["text"]))
                if refs or refs is None:
                    # False keeps the hub from retrying a failed lookup.
                    request["ask_refs"] = refs if refs is not None else False
                    if len(json.dumps(request)) > RELAY_TEXT_LIMIT:
                        del request["ask_refs"]
            try:
                result = hub_call(request, timeout=220)
            except StoreError as exc:
                if args.command == "unlink" and str(exc).startswith(OLD_HUB_REFUSALS):
                    raise StoreError(
                        "The Telegram hub runs an older Telegram Control without unlink. "
                        "The topic stays open until the hub is updated and prunes it."
                    ) from None
                if args.command == "rename" and str(exc).startswith(OLD_HUB_REFUSALS):
                    raise StoreError(
                        "The Telegram hub runs an older Telegram Control without rename. Nothing was renamed."
                    ) from None
                if args.command == "handover" and str(exc).startswith(OLD_HUB_REFUSALS):
                    raise StoreError(
                        "The Telegram hub runs an older Telegram Control without lead topics. "
                        "Nothing was moved."
                    ) from None
                raise
        else:
            with DurableStore(bridge.CONFIG_DIR / "controller.sqlite3") as store:
                result = handle_action(store, terminal, request)
        if result.get("queued"):
            # A pull peer whose hub has not answered within PULL_WAIT: the
            # request stays spooled and the hub runs it on its next watch.
            result["note"] = "The Telegram hub has not answered yet; the request is queued for it."
        elif args.command == "link" and is_lead(terminal) and not result.get("lead"):
            result["note"] = "The Telegram hub has no lead topics yet: this is an ordinary topic."
        if args.command == "end-session" and args.confirm is not None and not result.get("queued"):
            result = finish_session_teardown(terminal, result)
        print(json.dumps(result))
        return 0
    except (OSError, KeyError, ValueError, subprocess.SubprocessError, StoreError, bridge.BridgeError, voice_responses.VoiceResponseError) as exc:
        if args.command == "relay":
            print(json.dumps({"error": str(exc)}))
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1


def run_prune(args: argparse.Namespace) -> dict:
    if hub_configured():
        raise StoreError("Run prune on the Telegram receiver; this host relays to a hub.")
    database = bridge.CONFIG_DIR / "controller.sqlite3"
    if not database.is_file():
        raise StoreError("This host has no Telegram Control store; run prune on the receiver.")
    with DurableStore(database) as store:
        return prune_topics(
            store, address=args.address, dry_run=args.dry_run,
            outbound_idle_days=args.outbound_idle_days,
        )


def run_retire_topics(args: argparse.Namespace) -> dict:
    if hub_configured():
        raise StoreError("Run retire-topics on the Telegram receiver; this host relays to a hub.")
    database = bridge.CONFIG_DIR / "controller.sqlite3"
    if not database.is_file():
        raise StoreError("This host has no Telegram Control store; run retire-topics on the receiver.")
    with DurableStore(database) as store:
        return retire_topics(
            store, args.icons or topic_icons.icons_path(), dry_run=args.dry_run, machine=args.machine,
        )


def bound_groups(store: DurableStore) -> list[tuple[int, str]]:
    return [
        (int(row["chat_id"]), row["display_name"])
        for row in store.connection.execute(
            """
            SELECT w.chat_id, w.display_name FROM forum_workspaces AS w
            JOIN surface_bindings AS root ON root.binding_id = w.forum_binding_id
            WHERE w.state = 'active' AND root.state = 'active'
                AND root.chat_id = w.chat_id AND root.message_thread_id = 0
                AND root.target_type = 'controller' AND root.target_id = 'control'
            ORDER BY w.display_name, w.chat_id
            """
        ).fetchall()
    ]


def check_groups(store: DurableStore) -> dict:
    """Each desk_groups and spaces entry with the bound group it resolves to, and every problem.

    An entry whose group is not bound (or names several) is a problem: links
    for it fall back to the next rule in select_group until the group is bound.
    """
    bound = bound_groups(store)
    entries, problems = desk_group_map()
    problems = list(problems)

    def resolve(where: str, group: str | int) -> dict:
        matches = [
            (chat_id, name) for chat_id, name in bound
            if (chat_id == group if isinstance(group, int) else name.casefold() == group.casefold())
        ]
        if len(matches) != 1:
            problems.append(
                f"{where} -> {group!r}: " + ("no bound group" if not matches else "several bound groups")
                + "; links fall back to the next rule."
            )
            return {"group": group, "bound": False}
        return {"group": matches[0][1], "chat_id": matches[0][0], "bound": True}

    desks = {key: resolve(f"desk_groups {key}", group) for key, group in entries.items()}
    spaces = {}
    raw_spaces = space_groups()
    if raw_spaces is not None:
        for space, group in raw_spaces.items():
            if isinstance(group, str) and group.strip():
                spaces[space] = resolve(f"spaces {space}", group)
            else:
                problems.append(f"spaces value for {space!r} is not a group name; ignored.")
    rights = []
    if bound:
        try:
            token = bridge.read_token()
            bot_id = int(bridge.api_call(token, "getMe")["id"])
        except (bridge.BridgeError, KeyError, TypeError, ValueError):
            bot_id = None
            problems.append("Could not identify the receiver bot; group rights unavailable.")
        for chat_id, name in bound:
            row = {"group": name, "chat_id": chat_id, "bound": True,
                   "status": None, "can_manage_topics": None, "can_change_info": None}
            if bot_id is not None:
                try:
                    member = bridge.api_call(token, "getChatMember", chat_id=chat_id, user_id=bot_id)
                    row["status"] = member.get("status") if member.get("status") in (
                        "member", "administrator", "creator", "restricted", "left", "kicked",
                    ) else None
                    for field in ("can_manage_topics", "can_change_info"):
                        if isinstance(member.get(field), bool):
                            row[field] = member[field]
                except bridge.BridgeError:
                    problems.append(f"Could not read bot rights for {name!r} ({chat_id}).")
            rights.append(row)
    return {
        "desk_groups": desks, "spaces": spaces,
        "bound_groups": [name for _, name in bound],
        "bound_group_rights": rights, "problems": problems,
    }


def run_check_groups() -> dict:
    if hub_configured():
        raise StoreError("Run check-groups on the Telegram receiver; this host relays to a hub.")
    database = bridge.CONFIG_DIR / "controller.sqlite3"
    if not database.is_file():
        raise StoreError("This host has no Telegram Control store; run check-groups on the receiver.")
    with DurableStore(database) as store:
        return check_groups(store)


def add_photo_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", type=Path)
    parser.add_argument("--caption", default="")
    parser.add_argument("--key", help="Stable delivery key. Defaults to a hash of the image and caption.")


if __name__ == "__main__":
    dispatch_installed_script(Path(__file__), "relay-helper")
    raise SystemExit(main())

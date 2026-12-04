"""Alert only the owner, from an unattended job, when a watched state changes.

`herdr-telegram alert-owner --key K --state down|up [--text T]` is meant for
a timer that runs a check every minute. The sender keeps one small state file
per key under ``~/.local/state/telegram-control/owner-alerts`` and posts only:

* when the key goes down (one alert),
* while it stays down, a reminder at most every ``--remind-minutes`` (60),
* when it comes back up, one recovery message with the outage duration.

A state that was never alerted (rate limited, Telegram unreachable) is tried
again on the next run, so an alert is delayed rather than lost. Delivery goes
to the owner's private chat on the receiver, never to a group: locally when
this host is the receiver, else through the relay hub with the
``owner-alert`` action, the one message kind that action accepts.

Every failure except bad arguments exits 0 with one log line on stderr, so the
calling timer never turns red because Telegram is down or not configured.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import time
from typing import Callable, Iterator, Optional

from durable_store import StoreError

KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SOURCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
EVENT = re.compile(r"[a-z0-9-]{1,40}")
TEXT_LIMIT = 500
MESSAGE_LIMIT = 1_000
REMIND_MINUTES = 60
PER_KEY_PER_HOUR = 6
OVERALL_PER_HOUR = 20
RECEIVER_PER_SOURCE_PER_HOUR = 30
HOUR = 60 * 60


class AlertError(StoreError):
    """The alert could not be sent now; the next run tries again."""


class NotConfigured(AlertError):
    """This host has neither a receiver nor a relay hub."""


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return base / "telegram-control" / "owner-alerts"


def plain_text(value: str, limit: int) -> str:
    """Printable text only, whitespace collapsed per line, capped with an ellipsis.

    Messages are sent without parse_mode, so Telegram renders no markup; this
    also drops control and bidi-override characters that could disguise text.
    """
    cleaned = "".join(
        character if character == "\n" or (character.isprintable() and not 0x202A <= ord(character) <= 0x202E
                                            and not 0x2066 <= ord(character) <= 0x2069)
        else " "
        for character in str(value)
    )
    lines = [" ".join(line.split()) for line in cleaned.splitlines()]
    text = "\n".join(line for line in lines if line).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def duration(seconds: float) -> str:
    minutes = max(0, int(seconds)) // 60
    days, minutes = divmod(minutes, 24 * 60)
    hours, minutes = divmod(minutes, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def message_for(kind: str, key: str, text: str, record: dict, now: float) -> str:
    detail = f"\n{text}" if text else ""
    if kind == "down":
        return f"DOWN: {key}{detail}"
    if kind == "reminder":
        return f"STILL DOWN for {duration(now - record['since'])}: {key}{detail}"
    return f"RECOVERED after {duration(record['since'] - record['down_since'])}: {key}{detail}"


def recent(stamps: object, now: float) -> list[float]:
    return [float(stamp) for stamp in stamps if now - float(stamp) < HOUR] if isinstance(stamps, list) else []


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, sort_keys=True))
    temporary.replace(path)


@contextmanager
def locked(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def transition(record: dict, state: str, now: float) -> dict:
    """Advance the key's record to `state`; a change resets what was notified."""
    if record.get("state") == state:
        return record
    # The send history survives a change, so a flapping key stays rate limited.
    history = {"sent": record["sent"]} if isinstance(record.get("sent"), list) else {}
    if state == "down":
        return {**history, "state": "down", "since": now, "notified": False}
    if record.get("state") == "down":
        # Nothing to recover from if the owner never heard it was down.
        return {**history, "state": "up", "since": now, "down_since": record["since"],
                "notified": not record.get("notified")}
    return {**history, "state": "up", "since": now, "notified": True}


def due(record: dict, now: float, remind_seconds: float) -> Optional[str]:
    if not record.get("notified"):
        return "down" if record["state"] == "down" else "up"
    if record["state"] == "down" and now - float(record.get("last_sent") or 0) >= remind_seconds:
        return "reminder"
    return None


def alert(
    key: str, state: str, text: str, *, send: Callable[[dict], dict],
    remind_minutes: float = REMIND_MINUTES, per_key: int = PER_KEY_PER_HOUR,
    overall: int = OVERALL_PER_HOUR, now: Optional[float] = None, directory: Optional[Path] = None,
) -> str:
    """Record `state` for `key` and send what is due. Returns a one-line outcome."""
    now = time.time() if now is None else now
    directory = directory or state_dir()
    path = directory / f"{key}.json"
    with locked(directory):
        record = transition(read_json(path), state, now)
        kind = due(record, now, remind_minutes * 60)
        if kind is None:
            write_json(path, record)
            return f"{key} {state}: nothing to send"
        sent = recent(record.get("sent"), now)
        totals = directory / ".overall.json"
        everything = recent(read_json(totals).get("sent"), now)
        if len(sent) >= per_key or len(everything) >= overall:
            write_json(path, record)
            return f"{key} {state}: {kind} held back by the rate limit; retrying on a later run"
        # One event id per message, kept across retries, so a relay call that
        # timed out after the receiver queued it is not delivered twice.
        if record.get("pending", {}).get("kind") != kind:
            record["pending"] = {"kind": kind, "event": f"{kind}-{secrets.token_hex(8)}"}
        write_json(path, record)
        request = {
            "action": "owner-alert",
            "key": key,
            "event": record["pending"]["event"],
            "text": message_for(kind, key, text, record, now),
        }
        result = send(request)
        record.update(notified=True, last_sent=now, sent=[*sent, now])
        record.pop("pending")
        write_json(path, record)
        write_json(totals, {"sent": [*everything, now]})
        # A pull peer's hub had not answered yet: the request is spooled, and its
        # event id keeps the hub from delivering it twice.
        outcome = result.get("alert") or ("queued for the hub" if result.get("queued") else "sent")
        return f"{key} {state}: {kind} {outcome}"


# Receiver side ------------------------------------------------------------


def owner_chat(config: dict) -> int:
    """The paired private chat with the owner; refuse anything that is a group."""
    try:
        chat_id = int(config["chat_id"])
        owner = int(config.get("owner_user_id") or chat_id)
    except (KeyError, TypeError, ValueError):
        raise AlertError("The receiver has no paired owner chat.") from None
    # Private chat ids are the user's own id and positive; groups are negative.
    if chat_id <= 0 or chat_id != owner:
        raise AlertError("The receiver's paired chat is not the owner's private chat.")
    return chat_id


def queue_owner_alert(store, config: dict, source: str, request: dict, *, now: Optional[float] = None) -> dict:
    """Queue one plain message to the owner's private chat; nothing else."""
    if set(request) != {"action", "key", "event", "text"} or request["action"] != "owner-alert":
        raise AlertError("An owner alert carries only a key, an event id and text.")
    key, event, text = request["key"], request["event"], request["text"]
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise AlertError("Use a lowercase alert key of up to 64 letters, digits or hyphens.")
    if not isinstance(event, str) or not EVENT.fullmatch(event):
        raise AlertError("The owner alert's event id is invalid.")
    if not isinstance(text, str) or not plain_text(text, MESSAGE_LIMIT):
        raise AlertError("An owner alert needs text.")
    if not SOURCE.fullmatch(source):
        raise AlertError("The owner alert's source is invalid.")
    chat_id = owner_chat(config)
    now = time.time() if now is None else now
    operation = f"owner-alert:{source}:{key}:{event}"
    store.connection.execute("BEGIN IMMEDIATE")
    try:
        state = store.outbox_operation_state(operation)
        if state is None:
            limit_key = f"owner-alert-rate:{source}"
            row = store.connection.execute(
                "SELECT value FROM controller_state WHERE key = ?", (limit_key,)
            ).fetchone()
            sent = recent(json.loads(row["value"]).get("sent") if row else [], now)
            if len(sent) >= RECEIVER_PER_SOURCE_PER_HOUR:
                raise AlertError(f"Owner alerts from {source} are over the hourly limit.")
            store.connection.execute(
                "INSERT INTO controller_state (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (limit_key, json.dumps({"sent": [*sent, now]}), now),
            )
            store.enqueue_api_call(operation, "sendMessage", {
                "chat_id": chat_id,
                "text": plain_text(f"{source} · {text}", MESSAGE_LIMIT),
                "link_preview_options": {"is_disabled": True},
            })
            state = "queued"
        store.connection.commit()
    except BaseException:
        store.connection.rollback()
        raise
    return {"alert": state}


# Command line ---------------------------------------------------------------


def add_arguments(parser: argparse.ArgumentParser) -> None:
    def key(value: str) -> str:
        if not KEY.fullmatch(value):
            raise argparse.ArgumentTypeError("use 1 to 64 lowercase letters, digits or hyphens")
        return value

    def positive(value: str) -> float:
        number = float(value)
        if not number > 0:
            raise argparse.ArgumentTypeError("must be greater than 0")
        return number

    parser.add_argument("--key", required=True, type=key, help="Stable name of what is watched.")
    parser.add_argument("--state", required=True, choices=("down", "up"))
    parser.add_argument("--text", help=f"Plain detail, capped at {TEXT_LIMIT} characters. Read from stdin when omitted and stdin is not a terminal.")
    parser.add_argument("--remind-minutes", type=positive, default=REMIND_MINUTES,
                        help="Remind at most this often while still down (default 60).")


def run(args: argparse.Namespace, send: Callable[[dict], dict]) -> int:
    text = args.text
    if text is None:
        text = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read(TEXT_LIMIT * 4)
    try:
        outcome = alert(args.key, args.state, plain_text(text, TEXT_LIMIT),
                        send=send, remind_minutes=args.remind_minutes)
    except NotConfigured as exc:
        outcome = f"{args.key} {args.state}: not sent. {exc}"
    except Exception as exc:  # noqa: BLE001 - a timer must never fail on delivery
        outcome = f"{args.key} {args.state}: not sent, retrying on a later run. {exc}"
    print(f"alert-owner: {outcome}", file=sys.stderr)
    return 0


def local_source() -> str:
    name = socket.gethostname().split(".")[0]
    return name if SOURCE.fullmatch(name) else "receiver"

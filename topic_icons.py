"""Record forum topic icons before a hub cutover deletes the topics, and reuse them.

The Bot API has no call that reads a topic's icon. Telegram reports it only in
service messages, which the receiver keeps verbatim in `telegram_updates`:

- `forum_topic_created` {name, icon_color, icon_custom_emoji_id}: on the
  creating message itself, and as `reply_to_message` on ordinary messages
  in the topic;
- `forum_topic_edited` {name?, icon_custom_emoji_id?}: when someone changes
  the name or icon later ("" means the icon was removed).

The latest edit wins over the creation. A topic the receiver never saw a
service message for is recorded with `icon_known: false`.

The record (`topic-icons.json`) lists each topic with its group, name, the
space its group maps to, and for a desk lead topic its machine and desk. On
the new hub, `icon_for` gives `createForumTopic` the recorded icon for a new
lead topic of the same desk, or for a topic with the same name in the same
group. Group photos are never touched.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import time
from typing import Iterable

import helper_paths


ICONS_FILE = "topic-icons.json"
FORMAT = 1


def local_machine() -> str:
    return socket.gethostname().split(".")[0]


def icons_path() -> Path:
    return helper_paths.CONFIG_DIR / ICONS_FILE


def _messages(update: dict) -> Iterable[dict]:
    for field in ("message", "edited_message"):
        message = update.get(field)
        if isinstance(message, dict):
            yield message


def _thread(message: dict) -> int | None:
    thread = message.get("message_thread_id")
    if isinstance(thread, int) and thread > 1:
        return thread
    # The creation service message is the topic's first message: its id is the thread id.
    if isinstance(message.get("forum_topic_created"), dict) and isinstance(message.get("message_id"), int):
        return message["message_id"]
    return None


def seen_icons(rows: Iterable[tuple[int, str]]) -> dict[tuple[int, int], dict]:
    """(chat_id, thread_id) -> what the service messages say, from (update_id, raw_json) rows."""
    seen: dict[tuple[int, int], dict] = {}
    for _, raw in sorted(rows, key=lambda row: row[0]):
        try:
            update = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(update, dict):
            continue
        for message in _messages(update):
            chat = message.get("chat") or {}
            thread = _thread(message)
            if not isinstance(chat.get("id"), int) or thread is None:
                continue
            entry = seen.setdefault((chat["id"], thread), {})
            entry["seen"] = True
            created = message.get("forum_topic_created")
            reply = message.get("reply_to_message")
            if not isinstance(created, dict) and isinstance(reply, dict):
                created = reply.get("forum_topic_created")
            if isinstance(created, dict) and "created" not in entry:
                entry["created"] = {
                    key: created[key] for key in ("name", "icon_color", "icon_custom_emoji_id") if key in created
                }
            edited = message.get("forum_topic_edited")
            if isinstance(edited, dict):
                if "icon_custom_emoji_id" in edited:
                    entry["emoji"] = edited["icon_custom_emoji_id"] or None
                if edited.get("name"):
                    entry["name"] = edited["name"]
    return seen


def deleted_topics(store) -> set[tuple[int, int]]:
    """Topics whose deletion Telegram already confirmed through the outbox."""
    deleted = set()
    for row in store.connection.execute(
        "SELECT params_json FROM outbox_messages WHERE method = 'deleteForumTopic' AND state = 'sent'"
    ):
        try:
            params = json.loads(row["params_json"])
            deleted.add((int(params["chat_id"]), int(params["message_thread_id"])))
        except (KeyError, TypeError, ValueError):
            continue
    return deleted


def collect_topics(store, *, machine: str | None = None, spaces: dict | None = None) -> list[dict]:
    """Every topic this receiver knows in its bound groups, with its icon.

    `machine` names this receiver for its own (local) Herdr terminals, so a
    lead recorded here matches the same desk once it is a peer of a new hub.
    """
    machine = machine or local_machine()
    groups = {
        int(row["chat_id"]): row["display_name"]
        for row in store.connection.execute("SELECT chat_id, display_name FROM forum_workspaces WHERE state = 'active'")
    }
    space_of = {
        str(group).casefold(): space for space, group in (spaces or {}).items() if isinstance(group, str)
    }
    leads: dict[int, dict] = {}
    for row in store.connection.execute(
        "SELECT value FROM controller_state WHERE key GLOB 'herdr-lead:*'"
    ):
        try:
            value = json.loads(row["value"])
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("binding_id"), int):
            leads[value["binding_id"]] = value
    topics: dict[tuple[int, int], dict] = {}
    for row in store.connection.execute(
        """
        SELECT binding_id, chat_id, message_thread_id, display_name, target_type, target_id, state
        FROM surface_bindings WHERE message_thread_id > 1 ORDER BY binding_id
        """
    ):
        chat, thread = int(row["chat_id"]), int(row["message_thread_id"])
        if chat not in groups:
            continue
        topic = topics.setdefault((chat, thread), {
            "chat_id": chat, "thread_id": thread, "group": groups[chat], "name": row["display_name"],
            "kind": "other", "binding_ids": [], "active": False,
        })
        topic["binding_ids"].append(int(row["binding_id"]))
        topic["active"] = topic["active"] or row["state"] == "active"
        if row["target_type"] == "herdr":
            if topic["kind"] == "other":
                topic["kind"] = "herdr"
            address = str(row["target_id"]).split(":", 1)[0]
            peer, separator, _ = address.partition("/")
            topic["machine"] = peer if separator else machine
        lead = leads.get(int(row["binding_id"]))
        if lead is not None and isinstance(lead.get("desk"), str):
            topic["kind"] = "lead"
            topic["desk"] = lead["desk"]
            topic["machine"] = lead.get("machine") or machine
    seen = seen_icons(
        (row["update_id"], row["raw_json"])
        for row in store.connection.execute("SELECT update_id, raw_json FROM telegram_updates")
    )
    for (chat, thread), entry in seen.items():
        if chat in groups and (chat, thread) not in topics:
            # A topic the owner made by hand, never bound to anything.
            name = entry.get("name") or (entry.get("created") or {}).get("name") or f"topic {thread}"
            topics[(chat, thread)] = {
                "chat_id": chat, "thread_id": thread, "group": groups[chat], "name": name,
                "kind": "other", "binding_ids": [], "active": False,
            }
    gone = deleted_topics(store)
    result = []
    for key in sorted(topics):
        if key in gone:
            continue
        topic, entry = topics[key], seen.get(key, {})
        created = entry.get("created") or {}
        topic["name"] = entry.get("name") or created.get("name") or topic["name"]
        topic["space"] = space_of.get(str(topic["group"]).casefold())
        topic["icon_custom_emoji_id"] = entry["emoji"] if "emoji" in entry else (
            created.get("icon_custom_emoji_id") or None
        )
        topic["icon_color"] = created.get("icon_color")
        topic["icon_known"] = bool(created) or "emoji" in entry
        result.append(topic)
    return result


def write_record(path: Path, topics: list[dict], *, machine: str) -> dict:
    record = {"format": FORMAT, "written_at": time.time(), "machine": machine, "topics": topics}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)
    return record


def read_record(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(record, dict) or record.get("format") != FORMAT or not isinstance(record.get("topics"), list):
        return None
    return record


def icon_for(
    group: str, name: str, *, machine: str | None = None, desk: str | None = None,
    path: Path | None = None,
) -> dict:
    """createForumTopic icon arguments recorded for this topic, or {}.

    A lead topic matches the recorded lead topic of the same desk (same machine
    first); any topic matches a recorded one with the same name in the same group.
    """
    record = read_record(path or icons_path())
    if record is None:
        return {}
    topics = [t for t in record["topics"] if isinstance(t, dict) and t.get("icon_known")]
    match = None
    if desk:
        leads = [t for t in topics if t.get("kind") == "lead" and t.get("desk") == desk]
        match = next((t for t in leads if machine and t.get("machine") == machine), None)
        if match is None and len(leads) == 1:
            match = leads[0]
    if match is None:
        named = [
            t for t in topics
            if str(t.get("group", "")).casefold() == group.casefold()
            and str(t.get("name", "")).casefold() == name.casefold()
        ]
        match = named[-1] if named else None
    if match is None:
        return {}
    icon = {}
    if isinstance(match.get("icon_custom_emoji_id"), str) and match["icon_custom_emoji_id"]:
        icon["icon_custom_emoji_id"] = match["icon_custom_emoji_id"]
    if isinstance(match.get("icon_color"), int):
        icon["icon_color"] = match["icon_color"]
    return icon

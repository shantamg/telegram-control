"""Resolve open desk asks mentioned in outgoing Herdr text."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket


PORTAL = "https://hq-bot.tailcc55f6.ts.net"
KEY = re.compile(r"(?<![\w-])(?P<quote>`?)(?P<key>[a-z0-9][a-z0-9-]{0,59})(?P=quote)(?![\w-])")
REF = re.compile(r"[0-9a-f]{16}|#a[0-9a-f]{10}")
LINK = re.compile(rf"(?:{re.escape(PORTAL)}/item/([0-9a-f]{{16}})|(#a[0-9a-f]{{10}}))(?![\w-])")
MACHINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
URL = re.compile(r"https?://[^\s<>`]+")
ASK_BEFORE = re.compile(r"""\bask(?:[ \t]*:[ \t]*|[ \t]+)[‘“"']?$""", re.IGNORECASE)
ASK_AFTER = re.compile(r"[ \t]+ask\b", re.IGNORECASE)
LOGGER = logging.getLogger(__name__)


def mentioned_keys(text: str) -> list[str]:
    prose = URL.sub(" ", text)
    keys = {}
    for match in KEY.finditer(prose):
        key = match["key"]
        if ("-" in key or match["quote"] or ASK_BEFORE.search(prose, 0, match.start())
                or ASK_AFTER.match(prose, match.end())):
            keys[key] = None
    return list(keys)


def read_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def desks_under(root: Path, depth: int = 3):
    # Same boundary as desk: stop inside a desk and skip symlinked children.
    if (root / "DESK.md").is_file():
        yield root
    elif depth:
        try:
            children = sorted(root.iterdir())
        except FileNotFoundError:
            return
        for child in children:
            if not child.is_symlink() and child.is_dir():
                yield from desks_under(child, depth - 1)


def machine_name() -> str:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        configured = (config / "desk" / "machine").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        configured = ""
    return os.environ.get("DESK_MACHINE") or configured or socket.gethostname().split(".")[0]


def item_ref(identity: str) -> str:
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


def snapshot_ref(identity: str, key: str) -> str | None:
    if REF.fullmatch(identity):
        return identity
    # Desk's snapshot stores machine:/absolute/desk/path:key identities.
    machine, _, rest = identity.partition(":")
    path, _, suffix = rest.rpartition(":")
    if MACHINE.fullmatch(machine) and path.startswith("/") and path.isprintable() and suffix == key:
        return item_ref(identity)
    return None


def open_refs(keys: list[str], origin_refs: object = None) -> dict[str, str] | None:
    """Map portal references to open keys, or return None if lookup fails."""
    if not keys or origin_refs is False:
        return {}
    wanted = set(keys)
    refs = {}
    if isinstance(origin_refs, dict):
        refs.update((ref, key) for ref, key in origin_refs.items()
                    if isinstance(ref, str) and REF.fullmatch(ref)
                    and isinstance(key, str) and key in wanted)
    try:
        root = Path(os.environ.get("DESK_ROOT", str(Path.home() / "desks"))).expanduser()
        machine = machine_name()
        snapshot = read_object(root / "hq" / "data" / "asks.json")
        if snapshot is not None:
            rows = snapshot.get("asks")
            if not isinstance(rows, list):
                raise ValueError("Expected an asks list")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                key, identity = row.get("key"), row.get("id")
                if (isinstance(key, str) and key in wanted and isinstance(identity, str)
                        and row.get("state", "open") == "open"):
                    ref = snapshot_ref(identity, key)
                    if ref is not None:
                        refs[ref] = key
        for desk in desks_under(root):
            for key in keys:
                path = desk / "ASKS" / f"{key}.json"
                record = read_object(path) if not path.is_symlink() else None
                if record is None:
                    continue
                if record.get("key") != key or not isinstance(record.get("state"), str):
                    raise ValueError("Invalid ask record")
                ref = item_ref(f"{machine}:{desk.resolve()}:{key}")
                refs.pop(f"#a{ref[:10]}", None)
                if record["state"] == "open":
                    refs[ref] = key
                else:
                    refs.pop(ref, None)
    except (OSError, ValueError, RuntimeError):
        LOGGER.warning("Desk ask link lookup failed. Sending the original text.")
        return None
    return refs


def append_links(text: str, origin_refs: object = None) -> str:
    keys = mentioned_keys(text)
    refs = open_refs(keys, origin_refs)
    if not refs:
        return text
    existing = {item or anchor for item, anchor in LINK.findall(text)}
    full_anchors = {f"#a{ref[:10]}" for ref in existing.union(refs) if not ref.startswith("#a")}
    order = {key: index for index, key in enumerate(keys)}
    lines = []
    for ref, _ in sorted(refs.items(), key=lambda pair: (order[pair[1]], pair[0])):
        if ref in existing:
            continue
        if ref.startswith("#a"):
            if ref not in full_anchors:
                lines.append(f"{PORTAL}/{ref}")
        elif f"#a{ref[:10]}" not in existing:
            lines.append(f"{PORTAL}/item/{ref}")
    return text + "\n\nLinks:\n" + "\n".join(lines) if lines else text

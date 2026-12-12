"""Resolve open desk asks mentioned in outgoing Herdr text."""

import hashlib
import json
import os
from pathlib import Path
import re
import socket


PORTAL = "https://hq-bot.tailcc55f6.ts.net"
KEY = re.compile(r"(?<![\w-])(?P<quote>`?)(?P<key>[a-z0-9][a-z0-9-]{0,59})(?P=quote)(?![\w-])")
LINK = re.compile(rf"(?:{re.escape(PORTAL)}/item/([0-9a-f]{{16}})|#a([0-9a-f]{{10}}))(?![\w-])")
URL = re.compile(r"https?://[^\s<>`]+")
ASK_BEFORE = re.compile(r"\bask[ \t]+$", re.IGNORECASE)
ASK_AFTER = re.compile(r"[ \t]+ask\b", re.IGNORECASE)


def mentioned_keys(text: str) -> list[str]:
    prose = URL.sub(" ", text)
    keys = {}
    for match in KEY.finditer(prose):
        key = match["key"]
        if ("-" in key or match["quote"] or ASK_BEFORE.search(prose, 0, match.start())
                or ASK_AFTER.match(prose, match.end())):
            keys[key] = None
    return list(keys)


def read_object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def desks_under(root: Path, depth: int = 3):
    # Same boundary as desk: stop inside a desk and skip symlinked children.
    if (root / "DESK.md").is_file():
        yield root
    elif depth:
        try:
            children = sorted(root.iterdir())
        except OSError:
            return
        for child in children:
            if not child.is_symlink() and child.is_dir():
                yield from desks_under(child, depth - 1)


def machine_name() -> str:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    try:
        configured = (config / "desk" / "machine").read_text().strip()
    except OSError:
        configured = ""
    return os.environ.get("DESK_MACHINE") or configured or socket.gethostname().split(".")[0]


def open_refs(keys: list[str]) -> dict[str, str]:
    """Map opaque portal IDs to keys. Local records supersede HQ's snapshot."""
    if not keys:
        return {}
    root = Path(os.environ.get("DESK_ROOT", str(Path.home() / "desks"))).expanduser()
    machine = machine_name()
    wanted = set(keys)
    states = {}
    snapshot = read_object(root / "hq" / "data" / "asks.json").get("asks")
    if isinstance(snapshot, list):
        for row in snapshot:
            if not isinstance(row, dict):
                continue
            key, ident = row.get("key"), row.get("id")
            if (isinstance(key, str) and key in wanted and isinstance(ident, str)
                    and ident.endswith(f":{key}") and row.get("state", "open") == "open"):
                states[ident] = key
    for desk in desks_under(root):
        for key in keys:
            path = desk / "ASKS" / f"{key}.json"
            record = read_object(path) if not path.is_symlink() else {}
            ident = f"{machine}:{desk.resolve()}:{key}"
            if record.get("key") == key:
                if record.get("state") == "open":
                    states[ident] = key
                else:
                    states.pop(ident, None)
    return {hashlib.sha256(ident.encode()).hexdigest()[:16]: key for ident, key in states.items()}


def append_links(text: str, origin_refs: object = None) -> str:
    keys = mentioned_keys(text)
    refs = open_refs(keys)
    if isinstance(origin_refs, dict):
        for ref, key in origin_refs.items():
            if (isinstance(ref, str) and re.fullmatch(r"[0-9a-f]{16}", ref)
                    and isinstance(key, str) and key in keys):
                refs[ref] = key
    existing = {item or anchor for item, anchor in LINK.findall(text)}
    order = {key: index for index, key in enumerate(keys)}
    lines = [
        f"{key}: {PORTAL}/item/{ref}"
        for ref, key in sorted(refs.items(), key=lambda pair: (order[pair[1]], pair[0]))
        if ref not in existing and ref[:10] not in existing
    ]
    return text + "\n\nLinks:\n" + "\n".join(lines) if lines else text

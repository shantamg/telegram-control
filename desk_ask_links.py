"""Resolve open desk asks mentioned in outgoing Herdr text."""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat


PORTAL = "https://hq-bot.tailcc55f6.ts.net"
KEY = re.compile(r"(?<![\w-])(?P<quote>`?)(?P<key>[a-z0-9][a-z0-9-]{0,59})(?P=quote)(?![\w-])")
REF = re.compile(r"[0-9a-f]{16}|#a[0-9a-f]{10}")
LINK = re.compile(rf"(?:{re.escape(PORTAL)}/item/([0-9a-f]{{16}})|(#a[0-9a-f]{{10}}))(?![\w-])")
MACHINE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
URL = re.compile(r"https?://[^\s<>`]+")
ASK_BEFORE = re.compile(r"""\bask(?:[ \t]*:[ \t]*|[ \t]+)[‘“"']?$""", re.IGNORECASE)
ASK_AFTER = re.compile(r"[ \t]+ask\b", re.IGNORECASE)
LOGGER = logging.getLogger(__name__)
MAX_FILES = 256
MAX_DIRECTORY_ENTRIES = 2048
MAX_ASK_BYTES = 64 * 1024
MAX_TOTAL_BYTES = 4 * 1024 * 1024


def mentioned_keys(text: str) -> list[str]:
    prose = URL.sub(" ", text)
    keys = {}
    for match in KEY.finditer(prose):
        key = match["key"]
        if ("-" in key or match["quote"] or ASK_BEFORE.search(prose, 0, match.start())
                or ASK_AFTER.match(prose, match.end())):
            keys[key] = None
    return list(keys)


class LookupBudget:
    def __init__(self):
        self.files = MAX_FILES
        self.entries = MAX_DIRECTORY_ENTRIES
        self.bytes = MAX_TOTAL_BYTES

    def read_text(self, path: Path, limit: int) -> str | None:
        self.files -= 1
        limit = min(limit, self.bytes - 1)
        if self.files < 0 or limit < 0:
            raise ValueError("Desk ask lookup budget exhausted")
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow and path.is_symlink():
            raise ValueError("Symbolic link in desk ask lookup")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | nofollow)
        except FileNotFoundError:
            return None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError("Expected a bounded regular file")
            data = os.read(fd, limit + 1)
            self.bytes -= len(data)
            if len(data) > limit:
                raise ValueError("Desk ask file exceeds its size limit")
            return data.decode("utf-8")
        finally:
            os.close(fd)


def read_object(path: Path, budget: LookupBudget, limit: int) -> dict | None:
    text = budget.read_text(path, limit)
    if text is None:
        return None
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def desks_under(root: Path, budget: LookupBudget, depth: int = 3):
    # Same boundary as desk: stop inside a desk and skip symlinked children.
    if (root / "DESK.md").is_file():
        yield root
    elif depth:
        try:
            with os.scandir(root) as entries:
                children = []
                for entry in entries:
                    budget.entries -= 1
                    if budget.entries < 0:
                        raise ValueError("Desk directory lookup budget exhausted")
                    if entry.is_dir(follow_symlinks=False):
                        children.append(Path(entry.path))
        except FileNotFoundError:
            return
        for child in children:
            yield from desks_under(child, budget, depth - 1)


def machine_name(budget: LookupBudget) -> str:
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    configured = budget.read_text(config / "desk" / "machine", MAX_ASK_BYTES)
    return os.environ.get("DESK_MACHINE") or (configured or "").strip() or socket.gethostname().split(".")[0]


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
        if len(keys) > MAX_FILES:
            raise ValueError("Too many desk ask keys")
        budget = LookupBudget()
        root = Path(os.environ.get("DESK_ROOT", str(Path.home() / "desks"))).expanduser()
        machine = machine_name(budget)
        snapshot = read_object(root / "hq" / "data" / "asks.json", budget, MAX_TOTAL_BYTES)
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
        for desk in desks_under(root, budget):
            for key in keys:
                path = desk / "ASKS" / f"{key}.json"
                record = read_object(path, budget, MAX_ASK_BYTES)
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

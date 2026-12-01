#!/usr/bin/env python3
"""Keep Codex hook approvals current for allowlisted plugins, so their updates never stop a launch.

Codex pins each plugin hook approval to two hashes in the Codex home's config.toml:
the hook's declaration and the plugin bundle's contents. A plugin update changes
the bundle, so Codex asks for review again at the next start. This refreshes both
hashes for the plugins in ALLOWED only, before Codex starts. A hash computed here
that does not match Codex's own computation trusts nothing; Codex then shows its
usual review screen.

Usage: codex-plugin-trust.py [--check]   (CODEX_HOME selects the home, default ~/.codex)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import struct
import sys
import tempfile
from pathlib import Path

ALLOWED = {"pstack@open-pstack": ("open-pstack", "pstack")}
HOOKS_FILE = "hooks/hooks.json"
BACKUP = ".before-plugin-hook-trust"
HANDLER_FIELDS = {"type", "command", "commandWindows", "timeout", "async", "statusMessage"}


def snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def bundle_hash(root: Path) -> str:
    """Port of codex-rs/hooks/src/engine/plugin_fingerprint.rs."""
    root_bytes = os.fsencode(root)
    digest = hashlib.sha256(b"codex-plugin-bundle-v1")
    pending = [root_bytes]
    while pending:
        path = pending.pop()
        relative = os.path.relpath(path, root_bytes) if path != root_bytes else b""
        base = os.path.basename(relative)
        if base in (b"__pycache__", b".venv") or base.endswith((b".pyc", b".egg-info")):
            continue
        digest.update(struct.pack("<Q", len(relative)) + relative)
        info = os.lstat(path)
        if stat.S_ISDIR(info.st_mode):
            digest.update(b"directory")
            names = sorted(os.listdir(path))
            pending.extend(os.path.join(path, name) for name in reversed(names))
        elif stat.S_ISREG(info.st_mode):
            digest.update(b"file" + struct.pack("<Q", info.st_size))
            with open(path, "rb") as stream:
                digest.update(stream.read())
        else:
            raise ValueError(f"unsupported plugin entry {os.fsdecode(path)}")
    return "sha256:" + digest.hexdigest()


def declaration_hash(event: str, matcher: str | None, handler: dict) -> str | None:
    """Codex's hook_hash: sorted compact JSON of the normalized hook. None for shapes not modeled here."""
    if set(handler) - HANDLER_FIELDS or handler.get("type", "command") != "command":
        return None
    normalized = {"type": "command", "command": handler["command"],
                  "timeout": handler.get("timeout", 600), "async": handler.get("async", False)}
    if "statusMessage" in handler:
        normalized["statusMessage"] = handler["statusMessage"]
    identity = {"event_name": event, "hooks": [normalized]}
    if matcher is not None:
        identity["matcher"] = matcher
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def version_key(path: Path) -> tuple:
    return tuple(int(part) if part.isdigit() else -1 for part in re.split(r"[.+-]", path.name))


def approvals(home: Path) -> dict[str, tuple[str, str]]:
    """Trust records the installed allowlisted plugins need: key -> (declaration hash, bundle hash)."""
    wanted = {}
    for plugin_id, (marketplace, name) in ALLOWED.items():
        versions = [p for p in (home / "plugins/cache" / marketplace / name).glob("*") if p.is_dir()]
        if not versions:
            continue
        root = max(versions, key=version_key)
        hooks_path = root / HOOKS_FILE
        if not hooks_path.is_file():
            continue
        content = bundle_hash(root)
        for event, groups in json.loads(hooks_path.read_text()).get("hooks", {}).items():
            for group_index, group in enumerate(groups):
                for handler_index, handler in enumerate(group.get("hooks", [])):
                    declared = declaration_hash(snake(event), group.get("matcher"), handler)
                    if declared:
                        key = f"{plugin_id}:{HOOKS_FILE}:{snake(event)}:{group_index}:{handler_index}"
                        wanted[key] = (declared, content)
    return wanted


def section_pattern(key: str) -> re.Pattern:
    return re.compile(r'^\[hooks\.state\."' + re.escape(key) + r'"\]\n(?:(?!\[).*\n?)*', re.M)


def set_trust(text: str, key: str, declared: str, content: str) -> str:
    match = section_pattern(key).search(text)
    body = match.group(0) if match else f'[hooks.state."{key}"]\n'
    lines = [line for line in body.rstrip("\n").split("\n")
             if not line.startswith(("trusted_hash", "trusted_content_hash"))]
    updated = "\n".join([lines[0], f'trusted_hash = "{declared}"', f'trusted_content_hash = "{content}"',
                         *[line for line in lines[1:] if line.strip()]]) + "\n\n"
    if match:
        return text[:match.start()] + updated + text[match.end():]
    return text.rstrip("\n") + "\n\n" + updated


def refresh(home: Path, check: bool) -> list[str]:
    config = home / "config.toml"
    if not config.is_file():
        return []
    original = config.read_text()
    text = original
    changed = []
    for key, (declared, content) in approvals(home).items():
        match = section_pattern(key).search(text)
        current = match.group(0) if match else ""
        if f'trusted_hash = "{declared}"' in current and f'trusted_content_hash = "{content}"' in current:
            continue
        if "enabled = false" in current:
            continue
        changed.append(key)
        text = set_trust(text, key, declared, content)
    if changed and not check:
        backup = config.with_name(config.name + BACKUP)
        if not backup.exists():
            shutil.copy2(config, backup)
        if config.read_text() != original:
            return []
        fd, staged = tempfile.mkstemp(prefix=".config.toml.", dir=home)
        with os.fdopen(fd, "w") as stream:
            stream.write(text)
        os.chmod(staged, stat.S_IMODE(config.stat().st_mode))
        os.replace(staged, config)
    return changed


def main() -> int:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        changed = refresh(home, "--check" in sys.argv[1:])
    except (OSError, ValueError) as error:
        print(f"codex-plugin-trust: left approvals unchanged ({error})", file=sys.stderr)
        return 0
    if "--check" in sys.argv[1:]:
        print(json.dumps({"home": str(home), "stale": changed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

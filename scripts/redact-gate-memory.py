#!/usr/bin/env python3
"""Redact secrets in a resource-gate memory.jsonl, in place, once.

    scripts/redact-gate-memory.py <file> [--backup]

Applies the gate's own redaction (`redact` in deploy/resource-gate.py) to every string in every JSON line, and
to the whole of any line that is not JSON. The file is replaced atomically and left mode 0600. Prints only the
number of lines changed, never their contents.

No backup by default, because a backup keeps the secrets. --backup keeps the original beside the file as
<file>.bak-<UTC time>, mode 0600; delete it once the result is checked.

A gate that appends a line while the file is being replaced can lose that one line (a memory peak, not a run).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

GATE = Path(__file__).resolve().parents[1] / "deploy/resource-gate.py"


def load_redact():
    spec = importlib.util.spec_from_file_location("resource_gate", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.redact


def redact_value(value, redact):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_value(item, redact) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item, redact) for key, item in value.items()}
    return value


def redact_line(line: str, redact) -> str:
    body = line.rstrip("\n")
    try:
        parsed = json.loads(body)
    except ValueError:
        cleaned = redact(body)
    else:
        cleaned_value = redact_value(parsed, redact)
        cleaned = body if cleaned_value == parsed else json.dumps(cleaned_value)
    return cleaned + line[len(body):]


def write_private(directory: Path, prefix: str, data: bytes) -> Path:
    fd, staged = tempfile.mkstemp(prefix=prefix, dir=directory)  # mode 0600
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return Path(staged)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("file", type=Path)
    parser.add_argument("--backup", action="store_true", help="keep the original as <file>.bak-<time>, mode 0600")
    args = parser.parse_args()
    redact = load_redact()
    path = args.file
    original = path.read_bytes()
    lines = original.decode("utf-8", errors="surrogateescape").splitlines(keepends=True)
    cleaned = [redact_line(line, redact) for line in lines]
    changed = sum(before != after for before, after in zip(lines, cleaned))
    if changed:
        if args.backup:
            backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(original)
        staged = write_private(path.parent, f".{path.name}.", "".join(cleaned).encode("utf-8", errors="surrogateescape"))
        os.replace(staged, path)
    os.chmod(path, 0o600)
    print(changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Redact secrets in a resource-gate memory.jsonl, in place, once.

    scripts/redact-gate-memory.py <file> [--backup]

Applies `redact` below to every string in every JSON line, and to the whole of any line that is not JSON. The
gate itself no longer stores command text (see command_summary in deploy/resource-gate.py); this cleans a
memory.jsonl an earlier gate wrote. The file is replaced atomically and left mode 0600. Prints only the
number of lines changed, never their contents.

No backup by default, because a backup keeps the secrets. --backup keeps the original beside the file as
<file>.bak-<UTC time>, mode 0600; delete it once the result is checked.

A gate that appends a line while the file is being replaced can lose that one line (a memory peak, not a run).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

REDACTED = "[redacted]"
MAX_FIELD = 4096  # longer fields are cut first, which bounds the time a line takes
MAX_PASSES = 8  # a field still changing after this many passes is replaced whole
_R = re.escape(REDACTED)
_VALUE = r"""(?:'[^']*'|"(?:[^"\\]|\\.)*"|[^\s;&|'"()<>]+)"""  # a header value: it sits inside quotes
_SECRET_WORD = (r"(?:secret|token|passw(?:or)?d|pgpass|api[_-]?key|access[_-]?key|private[_-]?key|auth|credential"
                r"|cookie|sess(?:ion)?[_-]?id)")
# Words that name a secret only as a whole name or its last part: DB_PASS, ?sig=, X-Amz-Signature, connect.sid,
# SSH_KEY (but not KEYBOARD, MONKEY or CACHE_KEY_PREFIX)
_SECRET_TAIL = r"(?:pass|pwd|sig|signature|sid|session|key)"
_SECRET_NAME = rf"(?:[\w.-]*{_SECRET_WORD}[\w.-]*|(?:[\w.-]*[_.-])?{_SECRET_TAIL})"
_SECRET_FLAG = (r"(?:token|password|passwd|pass|passin|passout|secret|auth|api[-_]?key|access[-_]?token"
                r"|auth[-_]?token|client[-_]?secret|cookie|credentials?|[\w-]+[-_](?:token|password|secret|key))")
# Commands whose `-p <word>` is a path, port, pid or prompt, not a password
_P_NOT_PASSWORD = re.compile(r"(?:mkdir|cp|mv|scp|ssh|sftp|rsync|ps|pgrep|pkill|git|pytest|docker|podman|kubectl"
                             r"|nc|install|psql|pg_\w+|mysql\w*|mariadb[\w-]*)")
_COMMAND_PREFIXES = {"sudo", "env", "nice", "time", "command", "exec", "nohup"}
_OPENERS = {"'": "'", '"': '"', "$'": "'"}


class _Quotes:
    """The quote open at a position: None, "'", '"' or "$'". Positions asked in increasing order (as the matches
    of one pattern come) continue the scan from the last one, so a line costs one pass per pattern."""

    def __init__(self, text: str):
        self.text, self.i, self.state = text, 0, None

    def at(self, end: int) -> str | None:
        if end < self.i:
            self.i, self.state = 0, None
        self.state, self.i = _scan_quotes(self.text, self.i, end, self.state)
        return self.state


# The next character that can change each quote state: a backslash, the closing quote, or (outside quotes) an opener
_QUOTE_STOPS = {None: re.compile(r"""[\\'"$]"""), '"': re.compile(r'[\\"]'), "$'": re.compile(r"[\\']"),
                "'": re.compile("'")}


def _scan_quotes(text: str, i: int, end: int, state: str | None) -> tuple[str | None, int]:
    while i < end:
        stop = _QUOTE_STOPS[state].search(text, i, end)
        if not stop:
            return state, end
        i = stop.start()
        c = text[i]
        if state in (None, '"', "$'") and c == "\\":
            i += 2
            continue
        if state is None:
            if text.startswith("$'", i):
                state, i = "$'", i + 2
                continue
            if c in "'\"":
                state = c
        elif c == _OPENERS[state]:
            state = None
        i += 1
    return state, i


def _closing(text: str, i: int, close: str, escapes: bool) -> int:
    """The index just past the quote closing at or after `i`; the end of the text when it is never closed."""
    while i < len(text):
        if escapes and text[i] == "\\":
            i += 2
        elif text[i] == close:
            return i + 1
        else:
            i += 1
    return len(text)


def _word_end(text: str, start: int, quotes: _Quotes) -> int:
    """The end of the shell word starting at `start`: quotes, $'...', escapes and concatenations included. Inside a
    quoted string (`bash -c '... X=v'`) that string's own closing quote ends the word. A quote never closed runs
    to the end of the text, as in a command cut at 200 characters."""
    outer = quotes.at(start)
    close = _OPENERS[outer] if outer else None
    i = start
    while i < len(text):
        c = text[i]
        if c.isspace() or c in ";&|()<>" or c == close:
            break
        if close == '"' and text.startswith('\\"', i):  # an escaped quote inside "...": the inner shell's quote
            end = text.find('\\"', i + 2)
            i = len(text) if end < 0 else end + 2
        elif c == "\\":
            i += 2
        elif text.startswith("$(", i):
            i = _substitution_end(text, i + 2)
        elif c == "`":
            end = text.find("`", i + 1)
            i = len(text) if end < 0 else end + 1
        elif text.startswith("$'", i):
            i = _closing(text, i + 2, "'", True)
        elif c in "'\"":
            i = _closing(text, i + 1, c, c == '"')
        else:
            i += 1
    return min(i, len(text))


def _substitution_end(text: str, i: int) -> int:
    """The index just past the `)` closing a `$(` opened before `i`; the end of the text when it is never closed."""
    depth = 1
    while i < len(text):
        if text[i] == "\\":
            i += 1
        elif text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return len(text)


def _command_name(text: str, at: int) -> str:
    start = max(text.rfind(c, 0, at) for c in ";&|(\n'\"`") + 1
    for word in text[start:at].split():
        if "=" not in word and word not in _COMMAND_PREFIXES:
            return word.rsplit("/", 1)[-1]
    return ""


def _whole(word: str, match: re.Match, text: str) -> str:
    return REDACTED


def _after_colon(word: str, match: re.Match, text: str) -> str | None:
    """curl -u user:password keeps the user; -u root and -u 1000:1000 stay."""
    quote = word[0] if word[:1] in ("'", '"') and len(word) > 1 and word[-1] == word[0] else ""
    inner = word[1:-1] if quote else word
    user, colon, password = inner.partition(":")
    if not colon or not password or password.isdigit() or password == REDACTED or password.startswith("//"):
        return None
    if re.search(r"""['"`$\\]""", user):  # a quote, substitution or escape in the user: the word is not user:pass
        return REDACTED
    return f"{quote}{user}:{REDACTED}{quote}"


def _p_value(word: str, match: re.Match, text: str) -> str | None:
    """-p <password> (sshpass, many tools), except a number or port and the -p of mkdir, ssh, mysql, ..."""
    if re.fullmatch(r"[\d.:]+", word) or _P_NOT_PASSWORD.fullmatch(_command_name(text, match.start())):
        return None
    return REDACTED


def _url_user(match: re.Match) -> str:
    """https://TOKEN@host: userinfo that is not a plain lowercase user name is a token."""
    if re.fullmatch(r"[a-z_][a-z0-9_.-]{0,31}", match[2]):
        return match[0]
    return f"{match[1]}{REDACTED}@"


def _json_value(match: re.Match) -> str:
    value = match[2]
    for quote in ('\\"', '"'):
        if value.startswith(quote):
            return f"{match[1]}{quote}{REDACTED}{quote}"
    return f"{match[1]}{REDACTED}"


class _NamedPattern:
    """A pattern that holds a secret only when its captured name matches `name`. The regex finds each candidate
    name in one linear pass (the lookahead and backreference keep it from backtracking), and the name is checked
    once, instead of every secret word being tried at every character of a long word. Matches as re.finditer and
    re.sub would with the name test inside the regex: a candidate that fails is retried from its next character."""

    def __init__(self, pattern: str, group: int, name: str):
        self.pattern, self.group, self.name = re.compile(pattern, re.I), group, re.compile(name, re.I)

    def finditer(self, text: str):
        pos = 0
        while pos <= len(text) and (match := self.pattern.search(text, pos)):
            if self.name.fullmatch(match[self.group]):
                yield match
                pos = max(match.end(), match.start() + 1)
            else:
                pos = match.start() + 1

    def sub(self, replacement: str, text: str) -> str:
        out, pos = [], 0
        for match in self.finditer(text):
            out += [text[pos:match.start()], match.expand(replacement)]
            pos = match.end()
        return "".join(out) + text[pos:]


# A match ends where a secret shell word starts; the word, found by _word_end, goes to the function
_WORD_REDACTIONS = [
    # NAME=value, --api-key=value, ?token=value: a name holding a secret word
    (_NamedPattern(rf"(?<![\w.-])(?=([\w.-]+))\1=", 1, rf"{_SECRET_NAME}"), _whole),
    # --token value, -password value (not --token --next-flag)
    (re.compile(rf"(?<![\w-])--?{_SECRET_FLAG}\s+(?!-)", re.I), _whole),
    # openssl's pass:value
    (re.compile(r"(?<![\w-])pass:", re.I), _whole),
    (re.compile(r"(?<![\w-])(?:-u\s*|--user(?:\s+|=))(?!-)"), _after_colon),
    (re.compile(r"(?<![\w-])-p\s+(?!-)"), _p_value),
]
_REDACTIONS = [
    # scheme://user:password@host keeps the user; the password may hold @ or /, but host:port/path is no password
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^\s:/@'\"]*:)(?:[^\s'\"/]*|(?!\d+/)[^\s'\"]*)@", re.I),
     rf"\g<1>{REDACTED}@"),
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://)([^\s:/@'\"]+)@", re.I), _url_user),
    # JSON "password": "value", bare values and \"escaped\" JSON inside a double-quoted argument too
    (re.compile(rf'("{_SECRET_NAME}"\s*:\s*)({_R}|"(?:[^"\\]|\\.)*"?|[^\s,}}\]\'"]+)', re.I), _json_value),
    (re.compile(rf'(\\"{_SECRET_NAME}\\"\s*:\s*)({_R}|\\"(?:(?!\\")[^"])*(?:\\")?|[^\s,}}\]\\\'"]+)', re.I), _json_value),
    # Header-style `X-Api-Key: value`, `Authorization: Basic value`
    (_NamedPattern(rf"((?<![\w-])(?=([\w-]+))\2:\s*(?:(?:Bearer|Basic|Token)\s+)?)(?!//)"
                   rf"(?!{_R})(?!(?:Bearer|Basic|Token)\s){_VALUE}", 2, rf"[\w-]*{_SECRET_WORD}[\w-]*"),
     rf"\g<1>{REDACTED}"),
    (re.compile(rf"(\bBearer\s+)(?!{_R})[^\s'\"]+", re.I), rf"\g<1>{REDACTED}"),
    # Token shapes, also glued to what comes before (X=abcghp_...)
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,}|glpat-[A-Za-z0-9_-]{20,}"
                r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_-]*?[A-Za-z0-9]{20}[A-Za-z0-9_-]*"
                r"|xox[abprse]-[A-Za-z0-9-]{8,}|xapp-[A-Za-z0-9-]{10,}|A(?:KI|SI)A[0-9A-Z]{16}|eyJ[\w-]+\.eyJ[\w-]+\.[\w-]*"
                r"|npm_[A-Za-z0-9]{36}|hf_[A-Za-z0-9]{30,}|AIza[\w-]{35}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"
                r"|pypi-[\w-]{16,}"), REDACTED),
]
_GLUED_P = re.compile(r"(?<![\w-])(?:mysql\w*|mariadb[\w-]*|sshpass)\b")
_GLUED_PASSWORD = re.compile(rf"((?<![\w-])-p)(?!{_R})[^\s;&|]+")


def _redact_words(pattern: re.Pattern, replace, text: str) -> str:
    out, pos, quotes = [], 0, _Quotes(text)
    for match in pattern.finditer(text):
        if match.start() < pos:
            continue
        end = _word_end(text, match.end(), quotes)
        word = text[match.end():end]
        new = replace(word, match, text) if word else None
        if new is not None:
            out.append(text[pos:match.end()] + new)
            pos = end
    return "".join(out) + text[pos:]


def redact(command: str) -> str:
    """The command with secret values replaced by [redacted]: the whole shell word after a secret-named assignment
    or flag, curl -u's and a URL's password, a token in a URL, JSON secret keys' values, Bearer tokens, known token
    shapes, and -p<password> for mysql and sshpass. Names, flags and the rest of the line stay. A field is cut to
    MAX_FIELD characters, which bounds its time. Idempotent: a pass and the cut repeat until
    neither changes anything (a cut can leave a new partial match, such as `Authorization:Be`), and a field that
    has not settled after MAX_PASSES becomes [redacted] whole. Best effort, and known to miss: a
    secret that is only a positional argument or input (SQL in a heredoc, `gh secret set --body v`, `echo v |
    docker login --password-stdin`), names it does not know (PASSPHRASE, SIGNING_KEY_PEM, DB_PASS_PLAIN, -P),
    JSON beyond a flat "key": value (arrays, nested escapes, \\u-escaped keys), userinfo without a scheme, and
    the '"'"' quote trick inside `bash -c '...'`. It also over-redacts (`cargo test -p crate`,
    TOKENIZERS_PARALLELISM=false, `name:value` where the name holds auth or token). The gate itself stores no command text for this
    reason; this is only for cleaning what an earlier gate wrote."""
    command = command[:MAX_FIELD]
    for _ in range(MAX_PASSES):
        before = command
        for pattern, replacement in _REDACTIONS:
            command = pattern.sub(replacement, command)
        for pattern, replace in _WORD_REDACTIONS:
            command = _redact_words(pattern, replace, command)
        if _GLUED_P.search(command):
            command = _GLUED_PASSWORD.sub(rf"\g<1>{REDACTED}", command)
        command = command[:MAX_FIELD]
        if command == before:
            return command
    return REDACTED


def redact_value(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    return value


def redact_line(line: str) -> str:
    body = line.rstrip("\n")
    try:
        parsed = json.loads(body)
    except ValueError:
        cleaned = redact(body)
    else:
        cleaned_value = redact_value(parsed)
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
    path = args.file
    original = path.read_bytes()
    # Lines end at \n only: splitlines() would also split at U+2028, \x1c or \r inside a line
    lines = re.findall(r"[^\n]*\n|[^\n]+$", original.decode("utf-8", errors="surrogateescape"))
    cleaned = [redact_line(line) for line in lines]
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

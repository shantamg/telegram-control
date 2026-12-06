"""Check that the local speech runtime a receiver needs is actually installed.

A receiver transcribes Telegram voice notes and speaks replies on the machine
that holds the bot token. On Linux that runtime lives in one folder
(`helper_paths.SPEECH_RUNTIME_DIR`): a Python virtual environment with
sherpa-onnx and Piper, the Parakeet model files, and a Piper voice. It is easy
to leave behind when the receiver moves to another machine, and nothing else
notices until a voice note arrives. Every health surface (`status`, `doctor`,
`deploy/herdr-host.py check`, controller startup) and the voice handler itself
ask this module, so they agree on what is missing.

This module imports only `helper_paths`, so the standalone deploy script can
load it too.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import socket
import time
from pathlib import Path
from typing import Callable, Iterator, NamedTuple, Optional

import helper_paths


PARAKEET_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")
PIPER_VOICE_FILES = ("voice.onnx", "voice.onnx.json")


class Missing(NamedTuple):
    """One missing piece: a short label for a sentence, and where it should be."""

    label: str
    location: str

    def __str__(self) -> str:
        return f"{self.label} ({self.location})"


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def default_ffmpeg() -> Path:
    return helper_paths.resolve_binary(
        "ffmpeg_binary",
        Path("/opt/homebrew/bin/ffmpeg"),
        Path("/usr/local/bin/ffmpeg"),
        Path("/usr/bin/ffmpeg"),
        command_name="ffmpeg",
    )


def linux_speech_dir(home: Optional[Path] = None) -> Path:
    if home is None:
        return helper_paths.SPEECH_RUNTIME_DIR
    return home / ".local/share/telegram-control/speech"


def transcription_missing(
    speech_dir: Optional[Path] = None,
    ffmpeg: Optional[Path] = None,
) -> list[Missing]:
    """What the Linux receiver lacks to turn a voice note into text."""
    speech_dir = linux_speech_dir() if speech_dir is None else speech_dir
    ffmpeg = default_ffmpeg() if ffmpeg is None else ffmpeg
    missing = []
    python = speech_dir / "venv/bin/python"
    if not _executable(python):
        missing.append(Missing("speech Python environment", str(python)))
    absent = [name for name in PARAKEET_FILES if not (speech_dir / name).is_file()]
    if absent:
        missing.append(Missing("speech model", ", ".join(str(speech_dir / name) for name in absent)))
    if not _executable(ffmpeg):
        missing.append(Missing("ffmpeg", str(ffmpeg)))
    return missing


def synthesis_missing(speech_dir: Optional[Path] = None) -> list[Missing]:
    """What the Linux receiver lacks to speak a reply (ffmpeg is checked above)."""
    speech_dir = linux_speech_dir() if speech_dir is None else speech_dir
    missing = []
    piper = speech_dir / "venv/bin/piper"
    if not _executable(piper):
        missing.append(Missing("Piper speech synthesizer", str(piper)))
    absent = [name for name in PIPER_VOICE_FILES if not (speech_dir / name).is_file()]
    if absent:
        missing.append(Missing("Piper voice", ", ".join(str(speech_dir / name) for name in absent)))
    return missing


def report(speech_dir: Optional[Path] = None, ffmpeg: Optional[Path] = None) -> dict:
    """A health entry: `ok` is False when anything is missing, and says what."""
    transcription = transcription_missing(speech_dir, ffmpeg)
    synthesis = synthesis_missing(speech_dir)
    return {
        "ok": not transcription and not synthesis,
        "voice_notes": "ready" if not transcription else "cannot transcribe",
        "spoken_replies": "ready" if not synthesis else "cannot speak",
        "missing": [str(piece) for piece in transcription + synthesis],
    }


def machine_name() -> str:
    return socket.gethostname().split(".", 1)[0] or "this machine"


def plain_reason(missing: list[Missing], machine: Optional[str] = None) -> str:
    """One clause for the owner: 'the speech model is missing on hq-bot'."""
    machine = machine or machine_name()
    if not missing:
        return f"transcription failed on {machine}"
    labels = [piece.label for piece in missing]
    named = labels[0] if len(labels) == 1 else ", ".join(labels[:-1]) + " and " + labels[-1]
    verb = "is" if len(labels) == 1 else "are"
    return f"the {named} {verb} missing on {machine}"


# Peak memory of one transcription in 30-second pieces (linux_transcribe.py):
# 1.45 GB on hq-bot for a 4.5-minute note, against 3.7 GB decoded whole. Plus
# room for the machine's other work to grow while it runs. A transcription
# waits for this much to be available before it starts; starting short is how
# a voice note became a global out-of-memory kill on 2026-12-06 (UTC).
TRANSCRIPTION_MEMORY_MB = 2000
# How long a voice note waits for memory before it is deferred to a retry.
MEMORY_WAIT_SECONDS = 60
# How long it waits for another transcription on this machine to finish.
SLOT_WAIT_SECONDS = 15 * 60
POLL_SECONDS = 2.0


class TranscriptionDeferred(Exception):
    """This machine cannot transcribe right now; the note is kept and retried.

    `reason` is one clause for the owner, such as "hq-bot is short of memory".
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def available_memory_mb(meminfo: Path = Path("/proc/meminfo")) -> Optional[int]:
    """MemAvailable in MB, or None where the kernel does not report it."""
    try:
        for line in meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def transcription_lock_path() -> Path:
    return helper_paths.SPEECH_RUNTIME_DIR / "transcription.lock"


@contextlib.contextmanager
def transcription_slot(
    lock_path: Optional[Path] = None,
    required_mb: int = TRANSCRIPTION_MEMORY_MB,
    available: Optional[Callable[[], Optional[int]]] = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    machine: Optional[str] = None,
) -> Iterator[None]:
    """Hold this machine's one transcription slot, with memory to run it.

    One transcription at a time, machine-wide, through an advisory lock the
    kernel releases if the holder dies. Once it holds the lock it waits up to
    MEMORY_WAIT_SECONDS for `required_mb` to be available, then gives up with
    TranscriptionDeferred instead of starting a job the machine cannot fit.
    """
    lock_path = transcription_lock_path() if lock_path is None else lock_path
    available = available_memory_mb if available is None else available
    machine = machine or machine_name()
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(lock_path, "a") as handle:
        deadline = clock() + SLOT_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if clock() >= deadline:
                    raise TranscriptionDeferred(
                        f"{machine} is still transcribing another voice note"
                    ) from None
                sleep(POLL_SECONDS)
        try:
            deadline = clock() + MEMORY_WAIT_SECONDS
            while True:
                free = available()
                if free is None or free >= required_mb:
                    break
                if clock() >= deadline:
                    raise TranscriptionDeferred(
                        f"{machine} is short of memory ({free / 1024:.1f} GB free, "
                        f"transcription needs {required_mb / 1024:.1f} GB)"
                    )
                sleep(POLL_SECONDS)
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)

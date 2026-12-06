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

import os
import socket
from pathlib import Path
from typing import NamedTuple, Optional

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

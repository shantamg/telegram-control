"""Read and stage bounded photo uploads for the Herdr Telegram outbox."""

import os
from pathlib import Path
import re
import stat
import tempfile
import time


MAX_BYTES = 10_000_000
DIRECTORY = "herdr-photos"
INBOUND_DIRECTORY = "herdr-inbound"
INBOUND_DAYS = 7
STAGED_NAME = re.compile(r"[a-f0-9]{64}\.(png|jpg)")


def photo_type(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    raise ValueError("Choose a PNG or JPEG image.")


def read_photo(path: Path) -> bytes:
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            details = os.fstat(stream.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise ValueError("Choose a regular PNG or JPEG file.")
            if not 0 < details.st_size <= MAX_BYTES:
                raise ValueError("The image must be between 1 byte and 10 MB.")
            data = stream.read(MAX_BYTES + 1)
    except OSError:
        raise ValueError("The image file could not be read.") from None
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError("The image must be between 1 byte and 10 MB.")
    photo_type(data)
    return data


def stage_photo(database: Path, digest: str, data: bytes) -> Path:
    return stage_in(database.parent.resolve() / DIRECTORY, digest, data)


def stage_in(directory: Path, digest: str, data: bytes) -> Path:
    _, extension = photo_type(data)
    directory.mkdir(mode=0o700, exist_ok=True)
    details = directory.lstat()
    if (
        not stat.S_ISDIR(details.st_mode)
        or details.st_uid != os.getuid()
        or details.st_mode & 0o077
    ):
        raise ValueError("The Herdr photo queue directory must be private to the receiver.")
    destination = directory / f"{digest}.{extension}"
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".incoming-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)
    return destination


def stage_inbound_photo(root: Path, digest: str, data: bytes) -> Path:
    """Keep an image a Telegram user sent where the linked agent can read it.

    The agent reads it whenever it gets to the prompt, so nothing removes it on
    delivery; images older than INBOUND_DAYS go when the next one arrives.
    """
    staged = stage_in(root.resolve() / INBOUND_DIRECTORY, digest, data)
    oldest = time.time() - INBOUND_DAYS * 24 * 3600
    for other in staged.parent.iterdir():
        try:
            if STAGED_NAME.fullmatch(other.name) and other.lstat().st_mtime < oldest:
                other.unlink()
        except OSError:
            continue
    return staged


def remove_staged_photo(database: Path, path: str) -> None:
    photo = Path(path)
    directory = database.parent.resolve() / DIRECTORY
    if photo.parent != directory or not STAGED_NAME.fullmatch(photo.name):
        return
    try:
        if not directory.is_symlink():
            photo.unlink(missing_ok=True)
    except OSError:
        # Delivery has already reached a terminal state.
        pass

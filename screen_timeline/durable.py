"""Crash-safe file writing.

A phone loses power without warning: a battery dies mid-write, Android kills
Termux, the recorder is SIGKILLed by its own watchdog. Anything written the
ordinary way can end up half-written or invisible afterwards. Every file the
recorder must be able to trust therefore goes through here: write to a
temporary name in the same folder, flush it to the disk, rename it over the
target (an atomic operation), and flush the directory entry too, so the new
name survives the power cut as well.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Union

AtomicPath = Union[str, os.PathLike]


def fsync_directory(directory: AtomicPath) -> None:
    """Make a rename inside ``directory`` survive a sudden power cut.

    The rename itself is atomic, but the directory entry that records it is
    cached until the directory is flushed. Without this, a file can vanish
    again even though the rename already returned.
    """
    try:
        handle = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(handle)
    except OSError:
        pass
    finally:
        os.close(handle)


def atomic_write(path: AtomicPath, payload: bytes, mode: int | None = None) -> Path:
    """Replace ``path`` with ``payload`` so a crash never leaves a torn file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The calling thread is part of the name: two threads writing the same
    # target must never hand each other a half-written temporary file.
    partial = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.partial"
    try:
        with open(partial, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(partial, mode)
        os.replace(partial, target)
    finally:
        # A crash between create and replace must not leave litter behind.
        try:
            partial.unlink()
        except OSError:
            pass
    fsync_directory(target.parent)
    return target


def atomic_write_text(path: AtomicPath, text: str, mode: int | None = None) -> Path:
    return atomic_write(path, text.encode("utf-8"), mode)

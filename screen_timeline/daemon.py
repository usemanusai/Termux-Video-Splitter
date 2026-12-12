"""Daemon bookkeeping: the single-instance lock and the status file.

The menu is one process per invocation, so the state that has to survive
between invocations (running or not, where the session is, what is left to
deliver) lives in two small files in the state folder.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

from .config import state_dir

STATUS_NAME = "status.json"
LOCK_NAME = "daemon.lock"
QUEUE_NAME = "queue.db"
LOG_NAME = "daemon.log"
TOUCH_MARKER = "show_touches.previous"


class AlreadyRunning(RuntimeError):
    """Another recorder owns the queue."""


class DaemonLock:
    """Exclusive lock that marks one process as the owner of the queue."""

    def __init__(self) -> None:
        self.path = state_dir() / LOCK_NAME
        self._handle: Any = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise AlreadyRunning("another screen-timeline process is running") from None
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None

    @classmethod
    def holder_pid(cls) -> int | None:
        """Process id of the current owner, or None when nobody holds the lock."""
        path = state_dir() / LOCK_NAME
        try:
            handle = open(path, "r+", encoding="utf-8")
        except OSError:
            return None
        with handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.seek(0)
                text = handle.read().strip()
                return int(text) if text.isdigit() else -1
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return None


def read_status() -> dict[str, Any] | None:
    try:
        return json.loads((state_dir() / STATUS_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_status(status: dict[str, Any]) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    partial = directory / f".{STATUS_NAME}.{os.getpid()}.partial"
    partial.write_text(json.dumps(status, indent=1), encoding="utf-8")
    os.replace(partial, directory / STATUS_NAME)


def clear_status() -> None:
    for path in (state_dir() / STATUS_NAME,):
        try:
            Path(path).unlink()
        except OSError:
            pass

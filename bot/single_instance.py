"""One running copy per data folder, held by an OS lock on byte 0 of a lock file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import IO

try:
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows
    msvcrt = None
    import fcntl


def _try_lock(handle: IO[str]) -> bool:
    handle.seek(0)
    try:
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)
    except OSError:
        return False
    return True


def _unlock(handle: IO[str]) -> None:
    handle.seek(0)
    try:
        if msvcrt is not None:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:  # pragma: no cover
            fcntl.lockf(handle, fcntl.LOCK_UN, 1, 0)
    except OSError:
        pass


class InstanceLock:
    def __init__(self, path: Path, handle: IO[str]) -> None:
        self.path = path
        self._handle = handle

    def release(self) -> None:
        if self._handle.closed:
            return
        _unlock(self._handle)
        self._handle.close()


def acquire(path: Path | str) -> InstanceLock | None:
    """Returns a held lock, or None when another process already holds it."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = open(target, "a+", encoding="utf-8")
    if not _try_lock(handle):
        handle.close()
        return None
    # Byte 0 is locked, so the pid goes after it; readers skip the leading space.
    handle.seek(0)
    handle.truncate()
    handle.write(f" {os.getpid()}\n")
    handle.flush()
    return InstanceLock(target, handle)


def is_locked(path: Path | str) -> bool:
    target = Path(path)
    if not target.exists():
        return False
    with open(target, "a+", encoding="utf-8") as handle:
        if not _try_lock(handle):
            return True
        _unlock(handle)
        return False


def lock_pid(path: Path | str) -> int | None:
    # Windows locks are mandatory: byte 0 cannot be read while held, so read from byte 1.
    try:
        with open(path, "rb") as handle:
            handle.seek(1)
            text = handle.read(64).decode("ascii", "ignore").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None

"""An exclusive lock on an open file: the same three calls on every platform.

``fcntl.flock`` where there is one (macOS, Linux). Windows has none, so there the lock is one byte far
past anything these files hold (``msvcrt.locking``), and what the file says stays readable by everybody.
Either way the system drops the lock when the process holding it ends, which is what the callers rely on:
a killed process never leaves one behind.
"""

from __future__ import annotations

import errno
import os
import time

try:
    import fcntl
except ImportError:                  # Windows
    fcntl = None                     # type: ignore[assignment]
    import msvcrt

_BYTE = 1 << 30                      # where the lock sits on Windows
_RETRY_S = 0.05                      # how often lock() asks again there (msvcrt's own waiting form asks once a second)
_HELD = (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)


def try_lock(fd: int) -> bool:
    """Take the lock on ``fd`` unless somebody holds it. Raises OSError for anything but "held"."""
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            os.lseek(fd, _BYTE, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        if exc.errno in _HELD:
            return False
        raise
    return True


def lock(fd: int) -> None:
    """Take the lock on ``fd``, waiting for whoever holds it."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    while not try_lock(fd):
        time.sleep(_RETRY_S)


def unlock(fd: int) -> None:
    """Let go of the lock on ``fd``."""
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    os.lseek(fd, _BYTE, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

"""The lines a child process answers with, taken with a limit on the wait, on every platform.

``select`` waits on a pipe everywhere but Windows, where it takes sockets only. So one thread reads the
child's output to its end and the caller takes whole lines off a queue, waiting as long as it allows.
"""

from __future__ import annotations

import queue
import threading
from typing import Optional


class ChildLines:
    """Owns ``stream`` (a child's stdout pipe): reads it to its end, then closes it. The child ending is
    what ends the reading, so whoever ends the child has nothing left to close here."""

    def __init__(self, stream, name: str):
        self._lines: "queue.SimpleQueue[Optional[bytes]]" = queue.SimpleQueue()
        threading.Thread(target=self._read, args=(stream,), name=name, daemon=True).start()

    def _read(self, stream) -> None:
        try:
            with stream:
                for line in stream:
                    if line.endswith(b"\n"):      # a line cut short is a child that died while writing it
                        self._lines.put(line)
        except (OSError, ValueError):
            pass
        self._lines.put(None)

    def take(self, wait_s: float) -> Optional[bytes]:
        """The next line; None when the child's output has ended. Raises queue.Empty past ``wait_s``."""
        line = self._lines.get(timeout=wait_s)
        if line is None:
            self._lines.put(None)                 # the end stays the end, however often it is asked
        return line

    def drop(self) -> None:
        """Forget what came in unasked, so that it is not taken for the answer to the next request."""
        while True:
            try:
                if self._lines.get_nowait() is None:
                    self._lines.put(None)
                    return
            except queue.Empty:
                return

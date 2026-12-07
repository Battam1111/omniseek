"""The one cap on how much body text a tool answer carries, counted in UTF-8 bytes.

A caller's tool channel may cut a long answer out of the middle without telling OmniSeek: Copilot CLI
keeps the head and the tail of a pretty-printed tool result and puts "<output too long - dropped N
characters from the middle>" between them, so OmniSeek's own ``truncated`` said false over a holed body.
OmniSeek therefore cuts first, on a character boundary, and says so (``truncated`` true, and where to
continue): every window of long text an eye tool returns goes through ``fit_chars`` here, and nowhere
else, so the line is drawn once.

BODY_MAX_BYTES = 20000 is PROVISIONAL (calibrate on 2026-12-21). Derivation:
  - What survived the CLI (2026-12-07, Copilot CLI 1.0.9x, omniseek_read of YouTube captions): the
    pretty-printed copy of a Chinese answer (indented, non-ASCII kept raw) was cut to about 23.9 KB;
    Chinese bodies came through whole only up to about 8000 to 8300 characters, x 3 bytes = 24 to 25 KB.
  - English windows of 25000 characters (about 25 KB) were not cut, so the CLI may be measuring
    tokens rather than bytes. 20000 bytes is under the line on either reading: it is 6.7k Chinese
    characters or 20k ASCII ones.
  - 24 KB, less about 4 KB for what a body travels in (the JSON keys, the document metadata, the
    indentation the CLI adds), gives 20000.
  - Checked the same day through Copilot CLI 1.0.98's MCP channel (compact JSON answers of omniseek_read on
    YouTube captions): a Chinese answer of 10360 characters / 24.3 KB came through whole, one of 11445
    characters / 27.1 KB was cut (the cut copy keeps about 10600 characters), and an English one of
    30199 characters / 30.2 KB came through whole. So the trigger is token-like, not bytes: 20000 bytes
    keeps a Chinese answer near 9400 characters (under the line), and costs English windows about a
    third of what the channel would take. The calibration may replace bytes by a token estimate.
  Calibration: read Chinese and English bodies through the CLI at 18, 20, 22 and 24 KB, see where the
  dropped-from-the-middle marker first appears, and set this to the largest size without it less the
  envelope. Until then the value stays provisional.

One budget per answer. omniseek_gather runs several tools into ONE answer, so it splits the budget among its
calls (``share``); a tool whose answer carries two bodies (omniseek_transcribe with segments) splits it between
them the same way. ``budget()`` is what the code inside such a block may spend.
"""

from __future__ import annotations

import contextlib
import contextvars
from typing import Iterator, Optional

BODY_MAX_BYTES = 20000
# The least a share gets: below this a body is mostly paging overhead. 30 gathered calls x 512 is
# still under BODY_MAX_BYTES.
_SHARE_FLOOR = 512

_budget_var: contextvars.ContextVar[int] = contextvars.ContextVar("omniseek_body_budget", default=BODY_MAX_BYTES)


def budget() -> int:
    """Bytes of body the answer being built may carry (BODY_MAX_BYTES unless a ``share`` is open)."""
    return _budget_var.get()


@contextlib.contextmanager
def share(n: int) -> Iterator[int]:
    """Split the current budget ``n`` ways for the code inside (each part at least _SHARE_FLOOR).
    Tasks and worker threads started inside inherit it (they copy the context)."""
    part = max(budget() // max(int(n or 1), 1), _SHARE_FLOOR)
    token = _budget_var.set(part)
    try:
        yield part
    finally:
        _budget_var.reset(token)


def _width(ch: str) -> int:
    o = ord(ch)
    return 1 if o < 0x80 else 2 if o < 0x800 else 3 if o < 0x10000 else 4


def utf8_len(text: str) -> int:
    """Bytes ``text`` takes in UTF-8 (a lone surrogate counts as 3, as it would be written)."""
    return len(text.encode("utf-8", "surrogatepass"))


def fit_chars(text: str, max_bytes: Optional[int] = None) -> int:
    """How many leading characters of ``text`` fit in ``max_bytes`` of UTF-8 (default: ``budget()``).
    The cut is always on a character boundary; 0 only when even the first character does not fit."""
    limit = budget() if max_bytes is None else max(int(max_bytes), 0)
    head = text[:limit]  # a character takes at least one byte, so nothing past here can fit
    if utf8_len(head) <= limit:
        return len(head)
    used = 0
    for i, ch in enumerate(head):
        used += _width(ch)
        if used > limit:
            return i
    return len(head)


def _shares(sizes: list[int], total: int) -> list[int]:
    """Split ``total`` bytes among bodies of ``sizes`` bytes: the small ones keep all they have, the
    rest split what is left evenly (water-filling), so no body is cut while another below its share
    is cut too."""
    caps = [0] * len(sizes)
    left = total
    order = sorted(range(len(sizes)), key=lambda i: sizes[i])
    for k, i in enumerate(order):
        give = min(sizes[i], left // (len(order) - k))
        caps[i] = give
        left -= give
    return caps


def fit_documents(docs: list[dict], max_bytes: Optional[int] = None) -> list[dict]:
    """Fit the ``content`` of a list of tool documents into one budget (default ``budget()``), in place.
    A document cut here gets ``content_truncated`` true and ``content_full_chars`` (its whole length,
    kept when a preview cap already set it); read the rest with omniseek_read on its url."""
    limit = budget() if max_bytes is None else int(max_bytes)
    bodies = [d.get("content") if isinstance(d, dict) and isinstance(d.get("content"), str) else ""
              for d in docs]
    sizes = [utf8_len(b) for b in bodies]
    if sum(sizes) <= limit:
        return docs
    for d, body, size, cap in zip(docs, bodies, sizes, _shares(sizes, limit)):
        if size <= cap:
            continue
        d["content"] = body[:fit_chars(body, cap)]
        d["content_truncated"] = True
        d.setdefault("content_full_chars", len(body))
    return docs

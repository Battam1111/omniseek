"""Paging for a source asked for more items than one upstream page holds.

A source sends ``min(limit, page_max)`` per request, where ``page_max`` is the upstream's own
largest page (its published maximum, or the largest page a live probe got back when nothing is
published; each call site names its evidence). When the caller asks for more than one page holds,
the source pages: it stops when it has ``limit`` items, when the upstream has no next page, or when
the caller's deadline (``_guard.current_deadline``, the source's own fetch deadline) would not fit
another page. There is no other total cap.

Every page is a separate call of the source's own fetch function, so each one goes through the
same egress (shared http helpers, declared gates, breakers) as the first: a gated upstream's extra
pages wait in its line like any other request.

Repeats: an upstream whose ranking shifts between requests can hand an item on two pages. With ``key``
(item -> its id, None = no id) a repeated item is dropped and does not count toward ``limit``; a later
page that brings nothing new ends the paging.

Failures: the FIRST page keeps the source's own contract (its exception propagates, its ``None``
is returned as ``None``). A later page that raises or answers ``None`` ends the paging and the
items already collected are returned, since they are real results.

The deadline check: before a later page starts, the time left must exceed twice the duration of the
page just fetched plus ``gap_s`` (the upstream's declared minimum interval between starts, which
the gate will make the next page wait). PROVISIONAL: twice the last page is an allowance for its
own variance (a later page of the same query is the same request with another offset); a page that
starts and then runs past the deadline loses every collected item to the fetch backstop
(``fetcher._arun_bounded``), so stopping one page early is the cheaper error.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Optional

from omniseek.core import _guard

logger = logging.getLogger(__name__)

# (items, next_state); next_state None = the upstream has no next page.
PageResult = Optional[tuple[list, Any]]


def page_size(limit: int, page_max: int) -> int:
    """Items to ask for in one request: the caller's ``limit``, at most the upstream's page."""
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = 1
    return max(1, min(n, int(page_max)))


def room_for_another(last_page_s: float, gap_s: float) -> bool:
    deadline = _guard.current_deadline()
    if deadline is None:
        return True
    return time.monotonic() + 2.0 * last_page_s + gap_s < deadline


def _add(out: list, items: list, key: Optional[Callable[[Any], Any]], seen: set) -> int:
    """Append ``items`` to ``out``, skipping ones whose ``key`` was seen; returns how many were added."""
    if key is None:
        out.extend(items)
        return len(items)
    n = 0
    for it in items:
        k = key(it)
        if k is not None:
            if k in seen:
                continue
            seen.add(k)
        out.append(it)
        n += 1
    return n


def _numbered(fetch: Callable[[int, int], Any]):
    """Adapt ``fetch(page_index, n) -> items | None`` to the cursor form: a short page ends it."""
    def _wrap(items: Optional[list], index: int, n: int) -> PageResult:
        if items is None:
            return None
        return items, (index + 1 if len(items) >= n else None)
    return _wrap


async def apages(fetch: Callable[[Any, int], Awaitable[PageResult]], limit: int, page_max: int,
                 *, first: Any = None, gap_s: float = 0.0, label: str = "",
                 key: Optional[Callable[[Any], Any]] = None) -> Optional[list]:
    """Collect up to ``limit`` items. ``fetch(state, n)`` returns ``(items, next_state)`` or None;
    ``state`` is ``first`` for the first page, then the previous call's ``next_state``."""
    n = page_size(limit, page_max)
    out: list = []
    seen: set = set()
    state = first
    pages = 0
    while True:
        t0 = time.monotonic()
        try:
            got = await fetch(state, n)
        except Exception as exc:  # noqa: BLE001 (a later page keeps what was collected)
            if pages == 0:
                raise
            logger.warning("%s: page %d failed, keeping %d items: %s", label, pages + 1, len(out), exc)
            break
        if got is None:
            if pages == 0:
                return None
            break
        items, nxt = got
        pages += 1
        added = _add(out, items or [], key, seen)
        if len(out) >= limit or nxt is None or not items or (pages > 1 and not added):
            break
        if not room_for_another(time.monotonic() - t0, gap_s):
            logger.info("%s: stopped after page %d (%d items): deadline", label, pages, len(out))
            break
        state = nxt
    return out[:max(0, int(limit))]


def pages(fetch: Callable[[Any, int], PageResult], limit: int, page_max: int,
          *, first: Any = None, gap_s: float = 0.0, label: str = "",
          key: Optional[Callable[[Any], Any]] = None) -> Optional[list]:
    """``apages`` for a blocking source (runs on a worker thread; the deadline rides the copied context)."""
    n = page_size(limit, page_max)
    out: list = []
    seen: set = set()
    state = first
    count = 0
    while True:
        t0 = time.monotonic()
        try:
            got = fetch(state, n)
        except Exception as exc:  # noqa: BLE001
            if count == 0:
                raise
            logger.warning("%s: page %d failed, keeping %d items: %s", label, count + 1, len(out), exc)
            break
        if got is None:
            if count == 0:
                return None
            break
        items, nxt = got
        count += 1
        added = _add(out, items or [], key, seen)
        if len(out) >= limit or nxt is None or not items or (count > 1 and not added):
            break
        if not room_for_another(time.monotonic() - t0, gap_s):
            logger.info("%s: stopped after page %d (%d items): deadline", label, count, len(out))
            break
        state = nxt
    return out[:max(0, int(limit))]


async def anumbered(fetch: Callable[[int, int], Awaitable[Optional[list]]], limit: int, page_max: int,
                    *, gap_s: float = 0.0, label: str = "",
                    key: Optional[Callable[[Any], Any]] = None) -> Optional[list]:
    """``apages`` for an upstream paged by number or offset: ``fetch(index, n)`` gets page ``index``
    (0-based; offset = index * n) and returns its items or None. A page shorter than ``n`` is the last."""
    wrap = _numbered(fetch)

    async def _f(index: int, n: int) -> PageResult:
        return wrap(await fetch(index, n), index, n)
    return await apages(_f, limit, page_max, first=0, gap_s=gap_s, label=label, key=key)


def numbered(fetch: Callable[[int, int], Optional[list]], limit: int, page_max: int,
             *, gap_s: float = 0.0, label: str = "",
             key: Optional[Callable[[Any], Any]] = None) -> Optional[list]:
    """``anumbered`` for a blocking source."""
    wrap = _numbered(fetch)
    return pages(lambda index, n: wrap(fetch(index, n), index, n), limit, page_max,
                 first=0, gap_s=gap_s, label=label, key=key)

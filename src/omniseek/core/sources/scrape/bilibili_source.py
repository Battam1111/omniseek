"""B站 (Bilibili) adapter.

Uses Bilibili's public search API directly via httpx. No auth required
for basic video search. Subtitle extraction is a separate concern (would
need to fetch the subtitle file URL from the video page and parse it).
For now we expose video metadata + descriptions; subtitle support is
Phase 2.5 (see ROADMAP).

API endpoint: https://api.bilibili.com/x/web-interface/wbi/search/type

Migrated to ``BaseScrapeAdapter`` (template method): the base owns the
cache-check / cache-set / auto-register mechanism. The source-specific facts live
in the hooks — ``_raw_fetch`` (the anti-bot ``_abili_request``: a fresh session that
FIRST bootstraps the buvid cookies, plus the ``data.code != 0`` guard) and
``_to_documents`` (the per-video raw→doc mapping). Bilibili returns server order
(``order=totalrank``), so ``rank = False`` keeps that order verbatim (byte-identical
to the hand-written form). ``fetch_url`` + ``health_check`` are overridden because
they do real API I/O (the BV-id /view lookup and a live search probe).

COMMENT layer (mirrors the YouTube adapter's two-shape design): bilibili's top
comments come from the LEGACY keyless reply endpoint
``GET /x/v2/reply?type=1&oid=<aid>&sort=2`` (sort=2 = by likes; the newer
``x/v2/reply/wbi/main`` 403s without a WBI signature + buvid activation, so we stay
on the legacy one, which the buvid-bootstrapped session reaches). Comments key on
the video's ``aid`` (numeric), resolved from the BV-id via ``/x/web-interface/view``.
They surface in TWO shapes, both bounded to the top ~_MAX_COMMENTS by likes:
  * ``search(<BV-id or video URL>)`` returns the top comments as SEPARATE docs
    (one Document per comment: content=message, author=uname, signals=like,
    date from ctime, url=the video url). This mirrors the arXiv / YouTube
    "query is itself a video ref → by-ref lookup" convenience: a free-text search
    query never matches the strict BV-ref detector, so ordinary keyword video
    search (and broad fan-out) is byte-identical to before.
  * ``fetch_url(<video>)`` folds a bounded top-comments preview onto the single
    video doc, alongside the existing transcribe hint (preserved verbatim).
"""

from __future__ import annotations

import functools
import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

import anyio
import httpx

from omniseek.core import cache, http, paging, portal
from omniseek.core.normalize import Document, jsonsafe, mk_signal
from omniseek.core.sources.scrape._base import BaseScrapeAdapter


def _transcribe_hint() -> str:
    """The pointer to omniseek_transcribe appended to a video's description. The engine name comes from
    asr's configured model ids, never a hard-coded name (it once said Whisper after the switch)."""
    from omniseek.core import asr  # lazy: asr stays out of this module's import graph until needed
    return (f"\n\n[What is said is in the audio, and Bilibili shows its subtitles only after a login: omniseek_transcribe "
            f"turns it into text on this computer with {asr.engine_label()} (free; slow the first time, then kept; "
            f"diarize=True tells the speakers apart, with {asr.engine_label(diarize=True)})]")

logger = logging.getLogger(__name__)

SEARCH_API = "https://api.bilibili.com/x/web-interface/search/type"
# The video search's largest page_size: 50 (probed 2026-12-01: 42 and 50 answered that many, 51, 60,
# 80, 99 and 100 got code -400); `page` (1-based) pages on, up to numResults 1000.
_PAGE_MAX = 50
VIEW_API = "https://api.bilibili.com/x/web-interface/view"
# Legacy keyless reply endpoint. type=1 = video reply, sort=2 = by likes. The newer
# x/v2/reply/wbi/main 403s without a WBI signature + buvid activation, so we stay on
# the legacy one (still public; reachable from the buvid-bootstrapped session).
REPLY_API = "https://api.bilibili.com/x/v2/reply"
DEFAULT_TIMEOUT = 15
# One page is all the legacy reply endpoint gives without a login: the 3 highest-liked comments of a video
# with 242,668, and an empty page 2 (2026-12-01).
_MAX_COMMENTS = 30
# B站 expects browser-ish UA + a referer
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


async def _abili_request(url: str, params: dict, timeout: int = DEFAULT_TIMEOUT) -> httpx.Response:
    """Async ``_bili_request``: byte-faithful mirror of the two-GET buvid handshake in a FRESH
    per-call ``httpx.AsyncClient`` (fresh client = fresh cookie jar per call, exactly like the sync
    ``with http.HopClient(...)``). ONLY the two ``client.get`` egresses go async; the bootstrap-then-fetch
    order, the browser UA + Referer HEADERS, follow_redirects, timeout, and the best-effort bootstrap
    ``try/except`` are identical. This source keeps its OWN async client (not the shared ``http.aget*``
    pool) because the buvid cookie bootstrap + browser headers are precisely what the shared pool cannot
    provide, and bilibili's buvid cookies must not leak into the pool every other source shares."""
    async with http.AsyncHopClient(headers=HEADERS, timeout=timeout, follow_redirects=True) as client:
        try:
            await client.get("https://www.bilibili.com/")  # sets buvid3 / buvid4 cookies
        except Exception as exc:  # noqa: BLE001
            logger.debug("bilibili cookie bootstrap failed (continuing): %s", exc)
        return await client.get(url, params=params)


# ── BV-ref detection + comment fetch (the comment layer; see module docstring) ──────────
_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")


def _looks_like_video_ref(s: str) -> Optional[str]:
    """Return a BV-id IFF ``s`` is, on its own, a bilibili video URL or a bare BV-id
    (a single-token reference, not a free-text search query). Used to route
    ``search(<video ref>)`` to comment extraction without ever catching an ordinary
    keyword query: a query with whitespace is never a ref, and a bare token must match
    the ``BV`` + 10-char shape, or the URL must be on a bilibili host."""
    s = (s or "").strip()
    if not s or any(c.isspace() for c in s):
        return None  # multi-word query → ordinary video search, never comments
    host = urlparse(s).hostname or ""
    if "bilibili.com" in host or "b23.tv" in host:
        m = _BV_RE.search(s)
        return m.group(1) if m else None
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", s):
        return s
    return None


async def _abvid_to_aid(bvid: str) -> Optional[int]:
    """Async ``_bvid_to_aid``: byte-faithful mirror (SAME cache key + 24h ttl, the ``code != 0``
    guard, the ``aid > 0`` check, the failure -> None contract). The disk cache get/set go OFF the loop
    (``anyio.to_thread.run_sync``); the egress swaps to ``_abili_request``; ``resp.json()`` /
    ``raise_for_status`` are pure CPU on an already-read Response, so they stay on the loop."""
    key = cache.make_key("bilibili", "bvid_aid", bvid)
    cached = await cache.aget_once(key)
    if cached is not None:
        return cached or None  # cached 0/None memo means "could not resolve"
    try:
        resp = await _abili_request(VIEW_API, {"bvid": bvid})
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.debug("bilibili bvid→aid view fetch failed for %s: %s", bvid, exc)
        return None
    if data.get("code") != 0:
        logger.debug("bilibili view code %s for %s: %s", data.get("code"), bvid, data.get("message"))
        return None
    aid = (data.get("data") or {}).get("aid")
    if isinstance(aid, int) and aid > 0:
        await anyio.to_thread.run_sync(functools.partial(cache.set, key, aid, ttl=86400), limiter=portal.IO_LANE)
        return aid
    return None


async def _afetch_comments(aid: int, limit: int = _MAX_COMMENTS) -> list[dict]:
    """Async twin of ``_fetch_comments``: byte-faithful mirror (SAME cap, SAME cache key + 6h ttl, the
    ``code != 0`` guard, the ``replies`` list-guard, the ``[:cap]`` slice, and the ``[]``-on-failure
    memo). The disk cache get/set go OFF the loop; the legacy reply egress swaps to ``_abili_request``."""
    cap = max(1, min(limit, _MAX_COMMENTS))
    key = cache.make_key("bilibili", "comments", str(aid), cap)
    cached = await cache.aget_once(key)
    if cached is not None:
        return cached  # may be [] — a known "no comments / disabled" memo
    try:
        resp = await _abili_request(REPLY_API, {"type": 1, "oid": aid, "sort": 2})
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        logger.debug("bilibili comment fetch failed for aid %s: %s", aid, exc)
        return []
    if data.get("code") != 0:
        # code 12022 = comments closed; -404 = not found; etc. Treat as "no comments".
        logger.debug("bilibili reply code %s for aid %s: %s",
                     data.get("code"), aid, data.get("message"))
        return []
    replies = (data.get("data") or {}).get("replies") or []
    if not isinstance(replies, list):
        replies = []
    # The endpoint already returns highest-liked first (sort=2); just take the cap.
    ranked = [r for r in replies if isinstance(r, dict)][:cap]
    await anyio.to_thread.run_sync(functools.partial(cache.set, key, ranked, ttl=6 * 3600), limiter=portal.IO_LANE)
    return ranked


def _comment_to_document(reply: dict, bvid: str, aid: int, video_url: str) -> Document:
    """One legacy-reply dict → one Document (content=message, author=uname,
    signals=like, date from ctime, url=the video url)."""
    message = ((reply.get("content") or {}).get("message") or "").strip()
    member = reply.get("member") or {}
    author = member.get("uname") or None
    rpid = str(reply.get("rpid") or reply.get("rpid_str") or "")

    date = None
    ctime = reply.get("ctime")
    if isinstance(ctime, (int, float)):
        try:
            date = datetime.fromtimestamp(ctime, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            date = None

    return Document(
        source="bilibili",
        source_id=f"{bvid}:comment:{rpid}" if rpid else f"{bvid}:comment",
        url=video_url,  # a comment has no standalone URL; point at the video
        title=f"Comment by {author or 'an anonymous user'} on {bvid}",
        content=message or "",
        author=author,
        date=date,
        signals=mk_signal("likes", reply.get("like"),
                          kind="engagement", by="bilibili/reply_like"),
        metadata={
            "kind": "comment",
            "bvid": bvid,
            "aid": aid,
            "comment_id": rpid or None,
            "like_count": reply.get("like"),
            "reply_count": reply.get("rcount") or reply.get("count"),
            "raw": jsonsafe(reply),
        },
    )


class BilibiliAdapter(BaseScrapeAdapter):
    name = "bilibili"
    needs_credentials = False
    description = ("Bilibili: Chinese academic video (论文精读, 科研 vlog, 方法论讲解); "
                   "pass a BV-id/video URL as the query to get its top comments as docs")

    cache_ttl = 1800
    # Bilibili returns server order (order=totalrank); keep it verbatim.
    rank = False

    async def asearch(self, query: str, limit: int = 10) -> list[Document]:
        """Native-async ``search`` -> AsyncSearchCapable. SAME routing: a bare BV-id / bilibili
        video URL query returns that video's top comments as docs (async ``_acomments_search``); any other
        query goes the base async template path (``_asearch_via``: cache round-trip OFF the loop with the
        SAME cache key as ``search``, opt-in rank on the loop). Egress via ``_araw_fetch``; mapping via the
        SAME pure-CPU ``_to_documents``, so this is behavior-identical to ``search`` on both branches."""
        bvid = _looks_like_video_ref(query)
        if bvid:
            return await self._acomments_search(bvid, limit)
        return await self._asearch_via(query, limit)

    async def _acomments_search(self, bvid: str, limit: int) -> list[Document]:
        """Async ``_comments_search``: resolve the aid (async ``_abvid_to_aid``) then fetch the top
        comments (async ``_afetch_comments``, off-loop cache); the ``min(max(limit, 1), _MAX_COMMENTS)``
        cap, the ``replies[:limit]`` slice, and the per-comment ``_comment_to_document`` map (pure CPU, on
        the loop) are byte-identical to sync."""
        aid = await _abvid_to_aid(bvid)
        if not aid:
            return []
        video_url = f"https://www.bilibili.com/video/{bvid}"
        replies = await _afetch_comments(aid, limit=min(max(limit, 1), _MAX_COMMENTS))
        docs: list[Document] = []
        for r in replies[:limit]:
            try:
                docs.append(_comment_to_document(r, bvid, aid, video_url))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping bilibili comment: %s", exc)
        return docs

    async def _araw_fetch(self, query: str, limit: int) -> Optional[list]:
        """The anti-bot search call (``_abili_request``), paged by ``page``: each page asks
        ``page_size=min(limit, 50)``, ``order=totalrank``; raise_for_status, the ``code != 0`` guard,
        and the failure/error -> None contract (so the base caches a success list but not a miss)."""
        async def _page(index: int, n: int) -> paging.PageResult:
            try:
                resp = await _abili_request(
                    SEARCH_API,
                    {
                        "search_type": "video",
                        "keyword": query,
                        "page": index + 1,
                        "page_size": n,
                        "order": "totalrank",  # relevance + popularity hybrid
                    },
                )
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Bilibili search failed: %s", exc)
                return None

            if data.get("code") != 0:
                logger.warning("Bilibili API error: %s", data.get("message"))
                return None

            body = data.get("data") or {}
            # numPages, not the page's length, says whether there is more: under load the search
            # answers a shorter page (20 for page_size 50, seen 2026-12-01) in the middle of the results.
            more = index + 1 < int(body.get("numPages") or 0)
            return (body.get("result") or []), (index + 1 if more else None)
        return await paging.apages(_page, limit, _PAGE_MAX, first=0, label="bilibili",
                                     key=lambda v: v.get("bvid") or v.get("aid"))

    def _to_documents(self, raw, query: str, limit: int) -> list[Document]:
        """Result list → Documents (verbatim per-video map, slice to limit).

        The base does NOT re-slice, so the ``results[:limit]`` cut stays here,
        preserving the exact "take first N" semantics; a malformed video is skipped
        per-record (one bad record can't sink the rest)."""
        docs: list[Document] = []
        for v in (raw or [])[:limit]:
            try:
                docs.append(self._video_to_document(v))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping Bilibili video: %s", exc)
        return docs

    # --------------------------------------------------------------- fetch_url
    async def afetch_url(self, url: str) -> Optional[Document]:
        import re
        host = urlparse(url).hostname or ""
        if "bilibili.com" not in host:
            return None
        m = re.search(r"(BV[0-9A-Za-z]{10})", url)
        if not m:
            return None
        bvid = m.group(1)
        try:
            resp = await _abili_request("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Bilibili view fetch failed: %s", exc)
            return None
        if data.get("code") != 0:
            logger.warning("Bilibili view API code %s: %s", data.get("code"), data.get("message"))
            return None
        d = data.get("data") or {}
        date = None
        if d.get("pubdate"):
            try:
                date = datetime.fromtimestamp(d["pubdate"], tz=timezone.utc)
            except (ValueError, TypeError, OSError):
                date = None
        cover = d.get("pic") or ""
        media = [cover] if isinstance(cover, str) and cover.startswith("http") else []
        hint = _transcribe_hint()
        video_url = f"https://www.bilibili.com/video/{bvid}"
        content = (d.get("desc") + hint) if d.get("desc") else ""   # the handles stamp still says it is transcribable
        aid = d.get("aid")

        metadata = {"bvid": bvid, "aid": aid, "duration": d.get("duration"),
                    "view_count": (d.get("stat") or {}).get("view"),
                    "transcribe": "omniseek_transcribe for full spoken transcript"}

        # Fold a bounded TOP-COMMENTS preview onto the single video doc (the standalone
        # per-comment docs come from search(<BV-ref>); here we just surface the discussion
        # inline so the drill-down doc carries it too). Best-effort: a comment failure
        # never sinks the video doc.
        try:
            replies = await _afetch_comments(aid, limit=_MAX_COMMENTS) if isinstance(aid, int) and aid > 0 else []
        except Exception:  # noqa: BLE001
            replies = []
        if replies:
            preview_lines = []
            for r in replies:
                msg = ((r.get("content") or {}).get("message") or "").strip().replace("\n", " ")
                if not msg:
                    continue
                uname = (r.get("member") or {}).get("uname") or "?"
                like = r.get("like")
                like_s = f" ({like} likes)" if isinstance(like, (int, float)) else ""
                preview_lines.append(f"- **{uname}**{like_s}: {msg}")
            if preview_lines:
                content = content + "\n\n## Top comments\n\n" + "\n".join(preview_lines)
            metadata["comments_fetched"] = len(replies)
        else:
            metadata["comments_fetched"] = 0

        return Document(
            source="bilibili",
            source_id=bvid,
            url=video_url,
            title=d.get("title") or "(untitled)",
            content=content,
            author=(d.get("owner") or {}).get("name"),
            date=date,
            # views alone cannot say whether the comment section holds anything; stat.reply can.
            # mk_signal is None-safe, so a payload without it yields an honest None-valued signal
            # rather than a fabricated 0 (2026-07-25).
            signals={
                **mk_signal("views", (d.get("stat") or {}).get("view"),
                            kind="engagement", by="bilibili/view"),
                **mk_signal("comments", (d.get("stat") or {}).get("reply"),
                            kind="engagement", by="bilibili/stat.reply"),
            },
            media=media,
            metadata=metadata,
        )

    # ------------------------------------------------------------- health_check
    async def ahealth_check(self) -> tuple[bool, str]:
        try:
            resp = await _abili_request(
                SEARCH_API,
                {"search_type": "video", "keyword": "test", "page": 1, "page_size": 1},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("code") == 0:
                    return True, "OK"
                return False, f"API code {data.get('code')}: {data.get('message')}"
            return False, f"HTTP {resp.status_code}"
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------ field mapping
    @staticmethod
    def _video_to_document(v: dict) -> Document:
        # Bilibili returns title with <em> highlight tags around matches
        import re

        title = re.sub(r"</?em[^>]*>", "", v.get("title") or "(untitled)").strip()
        bvid = v.get("bvid") or ""
        # Non-video hits (type=ketang course / 'cheese') have no BV-id; their arcurl is the real
        # link. The API now returns it ABSOLUTE (https://www.bilibili.com/cheese/play/ss...), so only
        # protocol-relative ('//...') arcurls need the https: prefix — same idiom as the cover pic below.
        arcurl = (v.get("arcurl") or "").strip()
        if arcurl.startswith("//"):
            arcurl = "https:" + arcurl
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else arcurl

        # pubdate is unix timestamp
        date = None
        if v.get("pubdate"):
            try:
                date = datetime.fromtimestamp(v["pubdate"], tz=timezone.utc)
            except (ValueError, TypeError, OSError):
                date = None

        # Video cover image (B站 returns it as a protocol-relative or absolute URL).
        media: list[str] = []
        pic = v.get("pic") or v.get("cover") or ""
        if isinstance(pic, str) and pic.strip():
            pic = pic.strip()
            if pic.startswith("//"):
                pic = "https:" + pic
            if pic.startswith("http"):
                media.append(pic)

        return Document(
            source="bilibili",
            source_id=bvid or str(v.get("aid", "")),
            url=url,
            title=title,
            content=v.get("description") or "",
            author=v.get("author"),
            date=date,
            signals={   # play = views; video_review = the danmaku/comment count on a search hit
                **mk_signal("views", v.get("play"), kind="engagement", by="bilibili/play"),
                **mk_signal("comments", v.get("review") or v.get("video_review"),
                            kind="engagement", by="bilibili/review"),
            },
            tags=(v.get("tag") or "").split(",") if v.get("tag") else [],
            media=media,
            metadata={
                "bvid": bvid,
                "duration": v.get("duration"),
                "play_count": v.get("play"),
                "like_count": v.get("like"),
                "favorite_count": v.get("favorites"),
                "danmaku_count": v.get("video_review"),
                "subtitle": v.get("subtitle"),  # B站 sometimes returns subtitle preview text
                "raw": jsonsafe(v),
            },
        )

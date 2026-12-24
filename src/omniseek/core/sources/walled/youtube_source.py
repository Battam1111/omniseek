"""YouTube adapter — yt-dlp for search + comments, youtube-transcript-api for captions.

We treat YouTube as a "walled-garden-lite": no login required, but the
search, comment, and transcript extraction need specialized tooling. yt-dlp is
the de-facto standard for extracting YouTube metadata and comments;
youtube-transcript-api extracts auto-generated or manual captions.

Search uses yt-dlp's `ytsearch<N>:<query>` URL form. This is slower than
the YouTube Data API but needs no key. If the user wants higher throughput,
they can drop a YouTube Data API v3 key at <credentials>/youtube.json
— Phase 3.5 enhancement, not done yet.

Transcripts are pulled lazily — only when a doc's `fetch_url()` is called
or when explicitly requested. Pulling transcripts for every search result
would 5-10x the search latency.

Comments are pulled via yt-dlp `getcomments=True` (it scrapes the YouTube
comment thread, no key needed) and surface in TWO shapes, both bounded to the
top ~50:
  * fetch_url(<video>) folds a short comment preview onto the single video doc
    (alongside the transcript — the transcript behaviour is preserved verbatim).
  * search(<video url or 11-char id>) returns the top comments as SEPARATE docs
    (one Document per comment, content=text, author, signals=like_count,
    url=the video url). This mirrors the arXiv "query is an id → by-id lookup"
    convenience: a plain free-text query never matches the strict id/URL detector,
    so ordinary video search (and broad fan-out) is byte-identical to before.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse, parse_qs

from youtube_transcript_api import (
    YouTubeTranscriptApi,
    TranscriptsDisabled,
    VideoUnavailable,
)

import anyio

from omniseek.core import cache, fetcher
from omniseek.core.sources._base import SourceBase
from omniseek.core.normalize import Document, jsonsafe, mk_signal

# Single API instance reused across calls
_TRANSCRIPT_API = YouTubeTranscriptApi()

logger = logging.getLogger(__name__)


def _ytdlp():
    """Lazy yt_dlp handle: keeps the heavy lib off the startup import path (this adapter
    self-registers at boot, so a module-level import loaded yt_dlp on every service start). It is the
    eye's yt-dlp entry point (``omniseek.core.ytdlp``): the same ``YoutubeDL``, with its HTTP error answers
    noted for a running health check (a 429 reads "not verified", not "down")."""
    from omniseek.core import ytdlp
    return ytdlp

# How many comments a read of one video shows (yt-dlp would otherwise page the WHOLE thread, which
# on a popular video is thousands of round trips). search(<video ref>) takes the caller's limit.
_MAX_COMMENTS = 50

# yt-dlp options for search: lean, fast, no download
_YDL_SEARCH_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "extract_flat": True,  # Just metadata, don't dive into each video
    "default_search": "ytsearch",
    "noplaylist": True,
}

# yt-dlp options for single-video info fetch
_YDL_INFO_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "noplaylist": True,
}

# yt-dlp options for comment extraction: like _YDL_INFO_OPTS, plus getcomments
# and a hard max_comments cap so we never page the entire thread.
_YDL_COMMENTS_OPTS = {
    "quiet": True,
    "no_warnings": True,
    "skip_download": True,
    "noplaylist": True,
    "getcomments": True,
    "extractor_args": {"youtube": {"max_comments": [str(_MAX_COMMENTS)]}},
}


def _extract_video_id(url_or_id: str) -> Optional[str]:
    """Extract YouTube video ID from a URL or accept a raw 11-char ID."""
    if re.match(r"^[A-Za-z0-9_-]{11}$", url_or_id):
        return url_or_id
    parsed = urlparse(url_or_id)
    host = parsed.hostname or ""
    if "youtu.be" in host:
        return parsed.path.lstrip("/")
    if "youtube.com" in host:
        qs = parse_qs(parsed.query)
        v = qs.get("v")
        if v:
            return v[0]
        # /shorts/<id> or /embed/<id>
        m = re.match(r"^/(shorts|embed)/([A-Za-z0-9_-]{11})", parsed.path)
        if m:
            return m.group(2)
    return None


def _looks_like_video_ref(s: str) -> Optional[str]:
    """Return a video id IFF ``s`` is, on its own, a YouTube video URL or a bare
    11-char id (i.e. a single-token reference, not a free-text search query).

    Used to route ``search(<video ref>)`` to comment extraction without ever
    catching an ordinary keyword query: a query with whitespace is never a ref,
    and a bare token must match the 11-char id shape or be a youtube host URL."""
    s = (s or "").strip()
    if not s or any(c.isspace() for c in s):
        return None  # multi-word query → ordinary video search, never comments
    host = (urlparse(s).hostname or "")
    if "youtube.com" in host or "youtu.be" in host:
        return _extract_video_id(s)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    return None


def _fetch_comments(video_id: str, limit: int = _MAX_COMMENTS) -> list[dict]:
    """Pull up to ``limit`` top comments for a video via
    yt-dlp. Returns the raw comment dicts (text / author / like_count / timestamp /
    parent / is_pinned / ...), top-level first. Empty list on any failure or when
    comments are disabled. 6h-cached (comment counts drift but slowly).

    yt-dlp's ``getcomments`` returns ``info["comments"]`` — a flat list mixing
    top-level (parent == "root") and reply comments. We keep top-level first and
    promote any pinned comment to the front (highest-signal)."""
    cap = max(1, limit)
    key = cache.make_key("youtube", "comments", video_id, cap)
    cached = cache.get_once(key)
    if cached is not None:
        return cached  # may be [] — a known "no comments / disabled" memo

    opts = dict(_YDL_COMMENTS_OPTS)
    opts["extractor_args"] = {"youtube": {"max_comments": [str(cap)]}}
    try:
        with _ytdlp().YoutubeDL(opts) as ydl:
            info = ydl.extract_info(
                f"https://www.youtube.com/watch?v={video_id}", download=False
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("YouTube comment fetch failed for %s: %s", video_id, exc)
        return []

    comments = (info or {}).get("comments") or []
    if not isinstance(comments, list):
        comments = []
    # Order: pinned first, then top-level (parent == "root"), then the rest —
    # so the bounded slice keeps the highest-signal comments.
    def _rank(c: dict) -> tuple:
        pinned = 0 if c.get("is_pinned") else 1
        toplevel = 0 if (c.get("parent") in (None, "root")) else 1
        likes = c.get("like_count") or 0
        return (pinned, toplevel, -(likes if isinstance(likes, (int, float)) else 0))

    ranked = sorted((c for c in comments if isinstance(c, dict)), key=_rank)[:cap]
    cache.set(key, ranked, ttl=6 * 3600)
    return ranked


def _comment_to_document(comment: dict, video_id: str, video_url: str) -> Document:
    """One yt-dlp comment dict → one Document (content=text, author,
    signals=like_count, url=the video url)."""
    text = (comment.get("text") or "").strip()
    author = comment.get("author") or None
    cid = str(comment.get("id") or "")

    date = None
    ts = comment.get("timestamp")
    if isinstance(ts, (int, float)):
        try:
            date = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            date = None

    return Document(
        source="youtube",
        source_id=f"{video_id}:comment:{cid}" if cid else f"{video_id}:comment",
        url=video_url,  # a comment has no standalone URL; point at the video
        title=f"Comment by {author or 'unknown'} on {video_id}",
        content=text or "",
        author=author,
        date=date,
        signals=mk_signal("likes", comment.get("like_count"),
                          kind="engagement", by="youtube/comment_like_count"),
        metadata={
            "kind": "comment",
            "video_id": video_id,
            "comment_id": cid or None,
            "parent": comment.get("parent"),
            "is_pinned": bool(comment.get("is_pinned")),
            "is_favorited": bool(comment.get("is_favorited")),
            "author_is_uploader": bool(comment.get("author_is_uploader")),
            "author_is_verified": bool(comment.get("author_is_verified")),
            "author_url": comment.get("author_url"),
            "like_count": comment.get("like_count"),
            "raw": jsonsafe(comment),
        },
    )


def _ytdlp_age_note(stale_days: int = 60) -> str:
    """Say how old the installed yt-dlp is once it passes the staleness line, else say nothing.

    yt-dlp rots against YouTube faster than any other dependency here (YouTube rotates its player
    signatures continuously), and a stale build fails as an opaque 403 on the MEDIA fetch while
    metadata still works, which reads like a network problem and sends the reader hunting in the
    wrong place. The pin is a floor, not a ceiling, so nothing upgrades the deployed environment
    on its own: this puts the age on the instrument that already gets read.
    """
    try:
        from yt_dlp import version as _v
        stamp = str(getattr(_v, "__version__", "")).split(".")
        released = datetime(int(stamp[0]), int(stamp[1]), int(stamp[2]), tzinfo=timezone.utc)
        days = (datetime.now(timezone.utc) - released).days
        if days >= stale_days:
            return f" (yt-dlp {getattr(_v, '__version__', '?')} is {days} days old; upgrade it)"
    except Exception:  # noqa: BLE001 - an unreadable version must never fail a health check
        pass
    return ""


# The caption order OmniSeek read before it chose by the video's own language; still the last resort when
# that language is not known (or has no track) and none was asked for.
_FALLBACK_LANGUAGES = ("en", "zh-CN", "zh-Hans", "zh")


def _lang_base(code: str) -> str:
    return (code or "").strip().lower().replace("_", "-").split("-")[0]


def _pick(tracks: list, want: str):
    """The first track in YouTube's order whose code is ``want`` exactly, else whose primary subtag
    is (``zh`` takes ``zh-Hans``; ``zh-Hant`` takes ``zh``), else None."""
    w = (want or "").strip().lower().replace("_", "-")
    for t in tracks:
        if t.language_code.lower() == w:
            return t
    for t in tracks:
        if _lang_base(t.language_code) == _lang_base(w):
            return t
    return None


def _title_language(text: str) -> Optional[str]:
    """The language a title is written in, when its script names one: kana -> ja, hangul -> ko, Han
    -> zh. A Latin or other script names no single language: None."""
    han = kana = hangul = 0
    for ch in text or "":
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF:
            kana += 1
        elif 0xAC00 <= o <= 0xD7AF or 0x1100 <= o <= 0x11FF:
            hangul += 1
        elif 0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF:
            han += 1
    if kana:
        return "ja"
    if hangul:
        return "ko"
    return "zh" if han else None


def _choose_track(manual: list, generated: list, requested: str, original: Optional[str]):
    """(track, chosen_by, note) from the caption tracks of one video.

    Asked for a language: its manual track, else its auto-generated one. Otherwise, and when the asked
    one is missing: the original language's manual track, else its auto-generated one; then the order
    OmniSeek always used (_FALLBACK_LANGUAGES, manual before generated for each), then the first track."""
    note = None
    if requested:
        t = _pick(manual, requested) or _pick(generated, requested)
        if t is not None:
            return t, "language", None
        note = f"no caption track in {requested!r}; read the default track instead"
    if original:
        t = _pick(manual, original) or _pick(generated, original)
        if t is not None:
            return t, "original_language", note
    for lang in _FALLBACK_LANGUAGES:
        for pool in (manual, generated):
            for t in pool:
                if t.language_code == lang:
                    return t, "fallback_order", note
    for t in manual + generated:
        return t, "first_listed", note
    return None, None, note


def _track_card(t) -> dict:
    return {"language_code": t.language_code, "language": t.language, "is_generated": bool(t.is_generated)}


def _fetch_transcript(video_id: str, requested: str = "", info: Optional[dict] = None) -> Optional[dict]:
    """Fetch one caption track of a video: the one asked for (``requested``), else the video's
    original language (see _choose_track).

    Returns {text, track, tracks, original_language, original_language_from, note?}, or None when the
    video has no transcript / disabled subtitles / is unavailable, or {failed: reason} when listing or
    fetching the captions raised for a reason that may pass (network, rate limit, block): the read then
    says ``transcript_incomplete`` and OmniSeek's URL cache does not keep it. The original language is, in order:
    yt-dlp's ``language`` for the video, the language of YouTube's auto-generated track (it speech-
    recognises the audio in the language spoken), the script of the title (``info``).

    Uses youtube-transcript-api 1.x API:
        api = YouTubeTranscriptApi()
        api.list(video_id)  -> TranscriptList (manual tracks, then generated ones)
        transcript.fetch()  -> FetchedTranscript (iter of FetchedTranscriptSnippet)
    """
    info = info or {}
    hint, hint_from = (info.get("language") or None), "yt-dlp language"
    if not hint and _title_language(info.get("title") or ""):
        hint, hint_from = _title_language(info.get("title") or ""), "title script"
    key = cache.make_key("youtube", "caption-track", video_id, requested or "", hint or "")
    cached = cache.get_once(key)
    if cached is not None:
        return cached or None  # cached '' means we already know there's no transcript

    try:
        tlist = list(_TRANSCRIPT_API.list(video_id))
    except (TranscriptsDisabled, VideoUnavailable):
        # AUTHORITATIVE no-transcript (captions genuinely disabled / video unavailable): a durable fact,
        # so keep the 24h '' sentinel past the empty-FLOOR (re-checking every 5min would only hammer the
        # transcript API for something that will not change).
        cache.set(key, "", ttl=86400, authoritative_empty=True)
        return None
    except Exception as exc:  # noqa: BLE001
        # TRANSIENT (network / API error / blocked), NOT a proven no-transcript: no 24h sentinel.
        logger.debug("Transcript list raised for %s: %s", video_id, exc)
        return {"failed": f"listing the caption tracks failed: {type(exc).__name__}"}
    manual = [t for t in tlist if not t.is_generated]
    generated = [t for t in tlist if t.is_generated]
    original, original_from = hint, hint_from
    if info.get("language") is None and generated:
        # an auto-generated track is speech recognition of the audio: its language is the one spoken
        original, original_from = generated[0].language_code, "auto-generated track"
    chosen, chosen_by, note = _choose_track(manual, generated, requested, original)
    if chosen is None:
        # AUTHORITATIVE: listed transcripts successfully, there are none → durable fact, keep 24h.
        cache.set(key, "", ttl=86400, authoritative_empty=True)
        return None
    try:
        fetched = chosen.fetch()
        # fetched is iterable of FetchedTranscriptSnippet(text=..., start=..., duration=...)
        text = "\n".join(s.text.strip() for s in fetched if s.text and s.text.strip())
    except Exception as exc:  # noqa: BLE001
        logger.debug("Transcript fetch raised for %s (%s): %s", video_id, chosen.language_code, exc)
        return {"failed": f"fetching the {chosen.language_code} caption track failed: {type(exc).__name__}"}
    if not text:
        return None
    out = {"text": text, "track": {**_track_card(chosen), "chosen_by": chosen_by},
           "tracks": [_track_card(t) for t in tlist],
           "original_language": original, "original_language_from": original_from if original else None}
    if note:
        out["note"] = note
    cache.set(key, out, ttl=7 * 86400)  # transcripts rarely change; 7-day cache
    return out


class YouTubeAdapter(SourceBase):
    name = "youtube"
    needs_credentials = False
    stability = "scrape"   # no login, no browser, although this file is in walled/: on without anybody opting in
    # OWN the YouTube hosts (same declaration zhihu/xiaomuchong make). Without it the fetcher
    # cannot tell "nobody claimed this URL" from "the adapter that owns it failed", so a blocked
    # YouTube fetch fell through to the generic renderer and came back as a page shell with
    # status ok: a failure wearing a success's clothes.
    fetch_url_class = "fulltext"
    fetch_url_hosts = ("youtube.com", "youtu.be")
    description = (
        "YouTube: video search + transcript + top comments (PhD methodology channels, "
        "lectures, talks; pass a video URL/id as the query to get its comments as docs)"
    )

    def search(self, query: str, limit: int = 10) -> list[Document]:
        # Routing convenience (arXiv id_list precedent): if the query is itself a
        # single YouTube video URL or 11-char id, return that video's TOP COMMENTS
        # as separate docs. A multi-word / non-id query never matches, so ordinary
        # keyword video search (and broad fan-out) is byte-identical to before.
        ref_id = _looks_like_video_ref(query)
        if ref_id:
            return self._comments_search(ref_id, limit)

        key = cache.make_key("youtube", "search", query, limit)
        cached = cache.get_once(key)
        if cached is not None:
            return [Document.model_validate(d) for d in cached]

        # ytsearch<N>:<query> tells yt-dlp to do a YouTube search and return N results; yt-dlp
        # follows YouTube's continuation pages itself until it has N or the results run out.
        search_url = f"ytsearch{max(1, int(limit))}:{query}"
        try:
            with _ytdlp().YoutubeDL(_YDL_SEARCH_OPTS) as ydl:
                info = ydl.extract_info(search_url, download=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("YouTube search failed: %s", exc)
            return []

        entries = (info or {}).get("entries") or []
        docs: list[Document] = []
        for entry in entries[:limit]:
            if not entry:
                continue
            try:
                docs.append(self._entry_to_document(entry))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping YouTube entry: %s", exc)

        # A yt-dlp/network-failure empty must not pin [] for 30m (masks the outage); a genuine empty
        # re-checks in 5m. (The "" transcript sentinels above are deliberate negative caches, untouched.)
        cache.set(key, [d.model_dump(mode="json") for d in docs], ttl=1800 if docs else 300)
        return docs

    def _comments_search(self, video_id: str, limit: int) -> list[Document]:
        """Return up to ``limit`` top comments for one video, each as a doc."""
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        comments = _fetch_comments(video_id, limit=max(limit, 1))
        docs: list[Document] = []
        for c in comments[:limit]:
            try:
                docs.append(_comment_to_document(c, video_id, video_url))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Skipping YouTube comment: %s", exc)
        return docs

    async def afetch_url(self, url: str) -> Optional[Document]:
        if not _extract_video_id(url):
            return None
        # yt-dlp and the transcript API are blocking libraries: a worker thread
        return await anyio.to_thread.run_sync(self._read_url, url, limiter=fetcher._LEGACY_LIMITER)

    def _read_url(self, url: str) -> Optional[Document]:
        video_id = _extract_video_id(url)
        if not video_id:
            return None

        # Metadata (yt-dlp) and captions (the transcript API) are two INDEPENDENT egresses. yt-dlp
        # rots fast against YouTube and gets blocked on its own schedule, so coupling them meant a
        # yt-dlp block silently took the transcript down too, and the transcript is the half worth
        # having. Try both; decline only when BOTH come back empty.
        info = None
        try:
            with _ytdlp().YoutubeDL(_YDL_INFO_OPTS) as ydl:
                info = ydl.extract_info(
                    f"https://www.youtube.com/watch?v={video_id}", download=False
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("YouTube metadata fetch failed for %s: %s", url, exc)

        picked = _fetch_transcript(video_id, requested=fetcher.requested_language(), info=info)
        failed = (picked or {}).get("failed")
        transcript = picked["text"] if picked and not failed else None

        if info is None:
            if not transcript:
                return None  # both egresses empty: a real decline, and the fetcher now hears it
            doc = Document(
                source="youtube", source_id=video_id,
                url=f"https://www.youtube.com/watch?v={video_id}",
                title="(title unavailable)", content="",
                metadata={"metadata_unavailable": True},
            )
        else:
            doc = self._entry_to_document(info, include_full_description=True)
        if transcript:
            doc.content = doc.content + "\n\n## Transcript\n\n" + transcript
            doc.metadata["has_transcript"] = True
            doc.metadata["transcript_chars"] = len(transcript)
            doc.metadata["transcript_track"] = picked["track"]
            doc.metadata["transcript_tracks"] = picked["tracks"]
            doc.metadata["original_language"] = picked["original_language"]
            doc.metadata["original_language_from"] = picked["original_language_from"]
            if picked.get("note"):
                doc.metadata["transcript_note"] = picked["note"]
        else:
            doc.metadata["has_transcript"] = False
            if failed:
                doc.metadata["transcript_incomplete"] = failed

        # Augment with a bounded TOP-COMMENTS preview on the single video doc.
        # (The standalone per-comment docs come from search(<video ref>); here we
        # just surface the discussion inline so the drill-down doc carries it too.)
        try:
            comments = _fetch_comments(video_id, limit=_MAX_COMMENTS)
        except Exception:  # noqa: BLE001
            comments = []
        if comments:
            preview_lines = []
            for c in comments[:_MAX_COMMENTS]:
                text = (c.get("text") or "").strip().replace("\n", " ")
                if not text:
                    continue
                author = c.get("author") or "unknown"
                likes = c.get("like_count")
                likes_s = f" ({likes} likes)" if isinstance(likes, (int, float)) else ""
                preview_lines.append(f"- **{author}**{likes_s}: {text}")
            if preview_lines:
                doc.content = (
                    doc.content
                    + "\n\n## Top comments\n\n"
                    + "\n".join(preview_lines)
                )
            doc.metadata["comments_fetched"] = len(comments)
        else:
            doc.metadata["comments_fetched"] = 0
        return doc

    def health_check(self) -> tuple[bool, str]:
        # Probe with a tiny search
        try:
            with _ytdlp().YoutubeDL(_YDL_SEARCH_OPTS) as ydl:
                info = ydl.extract_info("ytsearch1:research methodology", download=False)
            if info and info.get("entries"):
                return True, "OK" + _ytdlp_age_note()
            return False, "empty response" + _ytdlp_age_note()
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:100]}"

    @staticmethod
    def _entry_to_document(entry: dict, include_full_description: bool = False) -> Document:
        video_id = entry.get("id") or _extract_video_id(entry.get("url") or "")
        url = entry.get("webpage_url") or (
            f"https://www.youtube.com/watch?v={video_id}" if video_id else entry.get("url", "")
        )

        title = entry.get("title") or "(untitled)"
        description = entry.get("description") or ""

        author = entry.get("uploader") or entry.get("channel") or None

        date = None
        upload_date = entry.get("upload_date")
        if upload_date and len(upload_date) == 8:
            try:
                date = datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=timezone.utc)
            except ValueError:
                date = None
        # release_timestamp is unix epoch
        ts = entry.get("release_timestamp") or entry.get("timestamp")
        if ts and not date:
            try:
                date = datetime.fromtimestamp(ts, tz=timezone.utc)
            except (ValueError, OSError):
                pass

        # Thumbnail URL — a vision-capable agent can view the video's cover.
        # yt-dlp gives either a single `thumbnail` or a `thumbnails` list of
        # {url, ...}; take the highest-res available, defensively.
        media: list[str] = []
        thumb = entry.get("thumbnail")
        if isinstance(thumb, str) and thumb.startswith("http"):
            media.append(thumb)
        elif not thumb:
            thumbs = entry.get("thumbnails")
            if isinstance(thumbs, list) and thumbs:
                last = thumbs[-1]
                if isinstance(last, dict):
                    u = last.get("url")
                    if isinstance(u, str) and u.startswith("http"):
                        media.append(u)

        return Document(
            source="youtube",
            source_id=video_id or url,
            url=url,
            title=title,
            content=description or "",
            author=author,
            date=date,
            signals=mk_signal("views", entry.get("view_count"),
                              kind="engagement", by="youtube/view_count"),
            tags=entry.get("categories") or [],
            media=media,
            metadata={
                "channel": entry.get("channel") or entry.get("uploader"),
                "channel_id": entry.get("channel_id"),
                "duration": entry.get("duration"),
                "view_count": entry.get("view_count"),
                "like_count": entry.get("like_count"),
                "comment_count": entry.get("comment_count"),
                "subtitle_languages": list((entry.get("subtitles") or {}).keys()),
                "automatic_caption_languages": list((entry.get("automatic_captions") or {}).keys()),
                "raw": jsonsafe(entry),
            },
        )


from omniseek.core.fetcher import register_adapter

register_adapter(YouTubeAdapter())

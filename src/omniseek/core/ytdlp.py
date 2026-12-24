"""The shared yt-dlp entry point for the sources that extract through yt-dlp.

yt-dlp sends through its own HTTP stack, which reaches nothing of OmniSeek: a health check that yt-dlp's
extraction failed on with HTTP 429 could only report the exception ("down"), and the guard sweep
could not drive these sources at all. So they build their extractor from this module
instead (``from omniseek.core import ytdlp`` then ``ytdlp.YoutubeDL(opts)``): the same class, and every
HTTP error answer yt-dlp gets (its ``HTTPError``, raised by ``YoutubeDL.urlopen`` for every request an
extractor makes) is noted for a running health check's ledger (``_probe``: a 429 is "not verified",
another error answer is evidence), with its host and Retry-After. Nothing else changes: same options,
same results, same exceptions, except where an extractor here stands in for a yt-dlp one that a site
change broke before upstream caught up (SlidesLive, below; the transcribe and frame paths build from
here too, so they get it). Outside a health check the note is a no-op. yt-dlp does not take the
airport-down backup route (eye.backup_route): while the airport is down, a request it could not send
says so in its message.

Importing this module imports yt_dlp (a base dependency), so the sources keep importing it lazily,
inside the call, as they did yt_dlp.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL as _YoutubeDL
from yt_dlp.extractor.slideslive import SlidesLiveIE as _SlidesLiveIE
from yt_dlp.networking.exceptions import HTTPError as _HTTPError
from yt_dlp.networking.exceptions import TransportError as _TransportError

from omniseek.core import _guard, _probe, backup_route, upstreams


def _note(exc: BaseException, req: Any) -> None:
    """Note one HTTP error answer for a running health check (never raises)."""
    try:
        resp = getattr(exc, "response", None)
        url = str(getattr(resp, "url", "") or getattr(req, "url", "") or req or "")
        _probe.note_response(getattr(exc, "status", None), where=urlsplit(url).hostname or url,
                             retry_after=upstreams.parse_retry_after(getattr(resp, "headers", None)))
    except Exception:  # noqa: BLE001 (recording must never break an extraction)
        pass


class SlidesLiveIE(_SlidesLiveIE):
    """yt-dlp's SlidesLive extractor that also reads the player token where SlidesLive keeps it now.

    SlidesLive's embed page dropped the ``data-player-token`` attribute: on 2026-12-21 the health
    probe on talk 38968057 failed with "Unable to extract player token" (yt-dlp 2026.08.19; upstream's
    extractor last changed 2025-10-14, yt-dlp #14619). The token now sits in the player's ``data-props``
    JSON as ``playerToken`` (HTML-escaped in the page), and the ``/player/<id>?player_token=`` call
    that follows takes it unchanged. The old attribute is tried first, so a page that goes back or a
    yt-dlp that reads the new place needs nothing from here; drop this class once upstream reads
    ``playerToken``. Same class name, so the same ie_key: ``YoutubeDL`` puts it in yt-dlp's own slot.
    """

    def _search_regex(self, pattern, string, name, *args, **kwargs):
        if name == "player token":
            token = super()._search_regex(pattern, string, name, default=None)
            if token:
                return token
            pattern = r'playerToken(?:&quot;|")\s*:\s*(?:&quot;|")([\w.-]+)'
        return super()._search_regex(pattern, string, name, *args, **kwargs)


class YoutubeDL(_YoutubeDL):
    """``yt_dlp.YoutubeDL`` whose HTTP error answers are noted (see the module docstring), with the
    SlidesLive extractor above in place of yt-dlp's own."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if SlidesLiveIE.ie_key() in self._ies:  # auto_init=False builds no list: leave that one alone
            self.add_info_extractor(SlidesLiveIE())

    def urlopen(self, req):
        _guard.refuse_cache_only(str(getattr(req, "url", "") or req))
        try:
            return super().urlopen(req)
        except _HTTPError as exc:
            _note(exc, req)
            raise
        except _TransportError as exc:
            backup_route.annotate(exc)
            raise

"""Full-text via the CDP real browser, for venues that BLOCK headless fetches but
render fine for a real browser. The search-index sources give only snippets for these
walled venues, yet the full post / article / answer IS reachable through the shared
Chrome (a real browser fingerprint; no login needed for the public content).

Verified by direct CDP test 2026-06-07 (NO login required for any of these):
  - quora.com      full answers (after expanding every "Continue Reading")
  - teamblind.com  full original post (comments may need login)
  - glassdoor.com  interview/review overview + Glassdoor-AI summary
  - maimai.cn      full /article/detail body (comments need login)
  - linkedin.com   full public POST body (/posts/ only; profiles/Track B are off-limits)
  - x.com          public profile timeline + tweets (twitter.com alias)
Added 2026-09-13, same discipline (probed the shared 9222 Chrome directly before claiming
the host; both render the real listing grid, zero anti-bot markers, no login):
  - propertyguru.com.sg  room/property search pages (1.4M chars of HTML, 264 S$ prices on
                         the Tanjong Pagar room-rental page). Plain-HTTP and the jina
                         fallback both get an anti-bot challenge page instead.
  - 99.co                same (1.5M chars, 499 S$ prices on /singapore/rent/rooms).
These two are the private-landlord listing layer: the co-living operators publish their own
prices, but the cheaper individual rooms only exist on these portals.
NOT usable from our datacenter egress IP (served a login/gateway page): HardwareZone
(forums.hardwarezone.com.sg) -> keep using its search-index source.

Workflow: DISCOVER via the matching search-index source, then omniseek_read the result
URL here for the full text. READ-ONLY, no login, URL-only (search() is []).
"""

from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlparse

from bs4 import BeautifulSoup

import anyio

from omniseek.core import portal
from omniseek.core.sources._base import SourceBase
from omniseek.core.normalize import Document, html_to_md, strip_base64_images
from omniseek.core.sources.walled._cdp import cdp_call, cdp_health, content_with_media, images_from_page

logger = logging.getLogger(__name__)

_MAX_CHARS = 1_000_000  # as web_fallback._MAX_CHARS
# Domains claimed for full-text CDP fetch (each verified to render for a real browser). A host is
# claimed only when it IS one of these or a subdomain of one. The old substring test let "x.com"
# match www.vox.com / www.netflix.com / www.dropbox.com / www.fedex.com and "99.co" match
# www.99.com, so a URL on those sites that no earlier adapter claimed was opened in the shared
# CDP browser.
_HOSTS = ("quora.com", "teamblind.com", "glassdoor.com", "maimai.cn",
          "linkedin.com", "x.com", "twitter.com",
          "propertyguru.com.sg", "99.co")
_HEALTH_URL = "https://www.quora.com/"

# Quora truncates long answers behind "Continue Reading"; clicking expands inline (no login).
# A no-op on the other venues (no such element).
_EXPAND_JS = (
    "() => { let n=0;"
    " const els=[...document.querySelectorAll('div,span,p,a,button')]"
    "  .filter(e=>e.children.length===0 && /^\\s*Continue Reading\\s*$/i.test(e.textContent||''));"
    " for(const e of els){ try{ e.click(); n++; }catch(_){} } return n; }"
)


class CdpFulltextAdapter(SourceBase):
    name = "cdp_fulltext"
    needs_credentials = False
    kind = "portal"
    explicit_only = "CDP real-browser full-text (pair with the search-index sources)"
    description = (
        "Full-text via the CDP real browser for venues that wall/403 headless but render for a "
        "real browser (Quora, Blind/teamblind, Glassdoor, 脉脉/maimai, LinkedIn public posts, "
        "X/Twitter profiles+tweets, PropertyGuru 与 99.co 的新加坡房源页). Discover via the "
        "matching search-index source, then omniseek_read the URL here to turn a snippet into the "
        "full post/article/answer. For the two SG property portals just omniseek_read a search-result "
        "URL directly (e.g. propertyguru.com.sg/property-for-rent/in-<area>/room-rental or "
        "99.co/singapore/rent/rooms): that is where the individual-landlord rooms live, priced "
        "well below the co-living operators. READ-ONLY, no login. LinkedIn limited to /posts/ "
        "(public Track A only)."
    )

    def search(self, query: str, limit: int = 10) -> list[Document]:
        return []  # discovery is the search-index sources' job; this adapter is URL-only

    def reads_url(self, url: str) -> bool:
        parts = urlparse(url)
        host = (parts.hostname or "").rstrip(".")
        if host.endswith("linkedin.com") and "/posts/" not in (parts.path or ""):
            return False   # public posts only, see _read_url
        return any(host == d or host.endswith("." + d) for d in _HOSTS)

    async def afetch_url(self, url: str) -> Optional[Document]:
        if not self.reads_url(url):
            return None
        # the CDP page drive blocks (cdp_call): a worker thread
        return await anyio.to_thread.run_sync(self._read_url, url, limiter=portal.IO_LANE)

    def _read_url(self, url: str) -> Optional[Document]:
        parsed = urlparse(url)
        host = (parsed.hostname or "").rstrip(".")  # hostname is lower-cased; a trailing dot is the same host
        if not any(host == d or host.endswith("." + d) for d in _HOSTS):
            return None
        # LinkedIn: ONLY public posts (Track A). Never profiles / relationship-graph (Track B,
        # legally off-limits per the operator's constraint).
        if "linkedin.com" in host and "/posts/" not in (parsed.path or ""):
            return None

        def _nav(page):
            page.wait_for_load_state("domcontentloaded", timeout=25000)
            # Adaptive settle: proceed as soon as the network goes quiet (most pages ~1-2s)
            # instead of a flat 3s dead-wait, capped at 6s so a chatty page still proceeds. The
            # 4 lazy-load scrolls below are UNCHANGED → recall is preserved; only the head wait shrinks.
            try:
                page.wait_for_load_state("networkidle", timeout=6000)
            except Exception:  # noqa: BLE001 — networkidle not reached within the cap → proceed
                pass
            for _ in range(4):  # scroll to load lazy-rendered content
                page.evaluate("window.scrollBy(0, document.body.scrollHeight)")
                page.wait_for_timeout(1100)
            try:  # expand Quora-style "Continue Reading" (no-op on other venues)
                if page.evaluate(_EXPAND_JS):
                    page.wait_for_timeout(2000)
                    page.evaluate(_EXPAND_JS)
                    page.wait_for_timeout(1200)
            except Exception:  # noqa: BLE001
                pass
            return {"url": page.url, "title": page.title() or "", "html": page.content(),
                    "images": images_from_page(page)}

        try:
            r = cdp_call(_nav, initial_url=url, timeout=95)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cdp_fulltext fetch_url failed (%s): %s", url, exc)
            return None

        soup = BeautifulSoup(r["html"], "lxml")
        for tag in soup(["script", "style", "noscript", "svg", "nav", "header", "footer", "aside"]):
            tag.decompose()
        main = soup.find("main") or soup.body
        # Emit MARKDOWN (Document.content contract) not flattened text, mirroring OmniSeek's other
        # markdownify paths (wechat/_rss/_stackexchange); try/except falls back to the old get_text on
        # pathological HTML, and strip_base64_images defuses inline data-URI blobs.
        if main:
            try:
                body = html_to_md(str(main))
            except Exception:  # noqa: BLE001 — markdownify can be picky on weird HTML
                body = main.get_text("\n", strip=True)
            body = strip_base64_images(body)
        else:
            body = ""
        body = re.sub(r"\n{3,}", "\n\n", body).strip()[:_MAX_CHARS]

        return Document(
            source="cdp_fulltext", source_id=url, url=r["url"],
            title=(r["title"] or "(untitled)").strip()[:200],
            content=content_with_media(body, r.get("images") or []) or "",
            media=(r.get("images") or []),
        )

    def health_check(self) -> tuple[bool, str]:
        cdp_ok, cdp_msg = cdp_health(ensure=True)
        if not cdp_ok:
            return False, f"CDP not reachable: {cdp_msg}"

        def _nav(page):
            page.wait_for_load_state("domcontentloaded", timeout=20000)
            page.wait_for_timeout(2000)
            return len(page.content())

        try:
            n = cdp_call(_nav, initial_url=_HEALTH_URL, timeout=50)
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:80]}"
        return (True, "OK (CDP real-browser fulltext)") if n > 5000 else (False, "probe page too small (blocked?)")


from omniseek.core.fetcher import register_adapter

register_adapter(CdpFulltextAdapter())

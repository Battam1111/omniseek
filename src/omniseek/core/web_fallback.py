"""Render-fallback for ad-hoc URLs no adapter claims: plain fetch, then Jina on a thin page.

``fetcher.afetch_url_with_reason`` (the ``omniseek_read`` URL path) tries every registered adapter until one
CLAIMS the URL. ~167 adapters cover specific sources, but there is NO generic "read any web
page" adapter, so a URL outside every adapter (a Next.js / SPA marketing page, a JS-walled
doc, an arbitrary blog) returns ``matched=false`` today: OmniSeek does not reach it at all.

This is the LAST RESORT, invoked by ``fetch_url`` ONLY after the adapter loop claims nothing,
so it costs the happy path zero: a claiming adapter returns first and this never runs.

Two-tier, cheapest-first:
  1. Plain ``http.get`` + a static-HTML text extraction (the same bs4 path news_scraper uses).
     If the page is server-rendered, that text is the whole content and we stop (no 2nd call).
     A JSON answer (``application/json`` or a ``+json`` type) is data, not a page: its body is the
     content as is (pretty-printed when it parses), tagged ``format:json``, never sent to Jina. A plain
     text answer (``text/*`` other than HTML / XML: source code, a README, a CSV) is the same: its body
     is the content byte for byte, indentation included, tagged ``format:text``.
  2. Only if the extracted text is THIN (a JS-wall / SPA shell whose body is client-rendered),
     re-fetch through ``https://r.jina.ai/<url>`` (Jina Reader runs real headless Chrome and
     returns LLM-ready markdown; free, keyless at 20 RPM, no key wired). We return that markdown.
A page that is not there is no content on either tier: a plain 404 / 410 (or a 400 / 422, the request
itself refused) stops before Jina, and a Jina render whose header says the target answered 4xx / 5xx is
that error page, never a read.

Before both tiers, a page of a client-rendered site listed in ``_SITE_DATA_READERS`` is read through
the data call the page itself makes for its body (``render:data``): its HTML is an empty shell and
Jina's render of it is not the article (qwen.ai/blog, see ``_read_qwen_blog``). Such a page is read
that way or not at all. A github.com file, commit or compare page is read as the text it shows (the
raw file, the ``.patch``) when GitHub serves that as text, else as the page (``_github_text_url``).

THE RAZOR: this RETRIEVES and returns raw page text / markdown. It renders NO judgment about
what the page MEANS; the agent reads the returned content and judges. The thin-trigger is a
mechanical char-count of extracted text, not a judgment of value. No LLM, no summarizer.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional
from urllib.parse import urlparse

from omniseek.core import _netguard, cache, diag, dns_absence, http, safeurl
from omniseek.core._guard import counts_against_upstream
from omniseek.core.normalize import Document, html_to_md, jsonsafe, strip_base64_images

logger = logging.getLogger(__name__)

# Below this many chars of EXTRACTED visible text, a plain fetch is treated as a JS-wall / SPA
# shell (nav + boilerplate, no body) and we escalate to the Jina render. A real server-rendered
# article clears this easily; a client-rendered shell does not. Mechanical, not a value judgment.
_THIN_CHARS = 600
_JINA_ENDPOINT = "https://r.jina.ai/"
_JINA_TIMEOUT = 30          # headless-Chrome render is slower than a plain GET
_MAX_CHARS = 1_000_000      # keep a pathologically long render payload sane

# A safe_fetch blocked_reason in THIS set means the untrusted target was SSRF-REFUSED: return None and
# do NOT escalate to Jina (never launder a blocked target through Jina's server-side fetch). It is
# EXACTLY _netguard's canonical SSRF-class reasons (private_ip / bad_scheme / bad_port / userinfo).
# "dns" is deliberately NOT here: _netguard.security_block_reason treats a dns miss as non-blocking
# ("not a security block, the real fetch will error itself"), so a merely-unresolvable URL falls
# through to Jina (which may resolve what our resolver could not) exactly like a plain-fetch-
# failed path, staying consistent with that ONE _netguard decision. A benign failure (timeout /
# fetch_error / oversize / redirect_loop) likewise falls through.
_SSRF_REFUSE = _netguard.SECURITY_BLOCK_REASONS

# Distinctive anti-bot interstitial phrases (Cloudflare / generic CAPTCHA walls / 知乎 / Anubis).
# Deliberately narrow: each string is challenge-page boilerplate no real article carries.
# Anubis (Techaro's proof-of-work wall) answers 200 text/html; seen 2026-11-03 on
# inria.hal.science/<id>/document, which came back as a matched render:plain read. Its static asset
# path is in every such page and survives a site rewriting the default sentence.
# SiteGround's IP-reputation wall answers 202 with a bare meta refresh to /.well-known/sgcaptcha/
# (seen 2026-11-07 on lemire.me and theprofessorisin.com from OmniSeek's exit); that fixed path is
# what a render of the wall carries (Jina's "URL Source:" line, for one), whatever the page says.
# Why refuse instead of return: a challenge page IS a failure. Returning it as a doc MASKS
# the true cause (an adapter that claims this host failed/timed out upstream and the URL
# leaked here), which is exactly how the 2026-07 "1p3a thread bodies unreadable" class stayed
# invisible for weeks: health saw liveness, callers saw matched=true junk, no failure surface.
_CHALLENGE_MARKERS = (
    "Just a moment...",
    "Performing security verification",
    "Verification successful. Waiting for",
    "Checking your browser before accessing",
    "page maybe requiring CAPTCHA",
    "验证您是否是真人",
    "安全验证 - 知乎",
    "set up Anubis to protect the server",
    "/.within.website/x/cmd/anubis/",
    "/.well-known/sgcaptcha/",
    # OpenReview's browser check (Cloudflare Turnstile behind its own page), seen 2026-11-09: the site
    # answers 307 to /challenge?redirect=<path>, titled "Verifying your browser". The redirect path is
    # the fixed part (checked on the redirect chain too, _challenge_redirect); the sentence catches a
    # render or a cached copy that no longer carries the address.
    "/challenge?redirect=",
    "Complete the check below to continue to OpenReview",
    # Cloudflare's WAF block page (403, titled "Attention Required! | Cloudflare"), seen 2026-11-18 on
    # reformparty.uk from every exit we have and through Jina: no check to pass, the request is refused.
    "Sorry, you have been blocked",
)
# A bot check whose one sign is its title: Imunify360's page, HTTP 200, no text of its own, reloading itself every
# five seconds (seen 2026-12-24 on immigratemanitoba.com, from one exit only). Compared with the whole title: in a
# text the same words could open a story.
_CHALLENGE_TITLES = ("One moment, please...",)

# Error screens a site's own framework shows when the page failed to load. Seen 2026-09-25 (routing
# audit): a Jina render came back reading "This page couldn’t load" (U+2019), was returned as a
# clean read and cached for an hour. That text is the h1 of Next.js's built-in error screen (next.js
# packages/next/src/client/components/builtin/global-error.tsx), whose document has no <title>.
# Older Next.js (the v14.2 default GlobalError in error-boundary.tsx) shows "Application error: a
# client-side / server-side exception has occurred" instead. Refused only when the page body is
# thin, i.e. the screen IS the page: an article quoting the message keeps its real body and is
# read.
_ERROR_SCREEN_MARKERS = (
    "This page couldn’t load",
    "Application error: a client-side exception has occurred",
    "Application error: a server-side exception has occurred",
)

# HTTP says the page is not there (RFC 9110 15.5.5 404 Not Found, 15.5.11 410 Gone): the server has no
# representation of it, so a headless render cannot make one, and the body sent is the site's own
# error page. Seen 2026-11-04: https://www.python.org/<a missing path> answered 404, went to Jina as a
# thin plain read and came back as a matched render:jina doc titled "Welcome to Python.org". Jina is
# another channel to the same server, so OmniSeek's one rule for retries and channels decides
# (_guard.counts_against_upstream): 404 / 410, and 400 / 422 (the request itself refused),
# are the server's answer and do not go to Jina.
_NOT_THERE = (404, 410)
# safe_fetch failures with no answer from the host: the connection or TLS handshake (fetch_error, timeout)
# or the local resolver (dns). Only these ask public DNS whether the name exists (dns_absence).
_NO_ANSWER = ("fetch_error", "timeout", "dns")
_NO_ANSWER_SAYS = {"fetch_error": "the connection failed", "timeout": "it did not answer in time",
                   "dns": "its name could not be looked up"}
# Jina's header block names the status its headless Chrome got for the target, in a line
# "Warning: Target URL returned error 404: Not Found". Any 4xx / 5xx there means the render IS an
# error page (not found, refused, rate limited, server error), whatever the plain fetch saw.
_JINA_TARGET_ERROR = re.compile(r"^Warning: Target URL returned error (\d{3})", re.M)


def challenge_marker(title: str, content: str) -> Optional[str]:
    """The _CHALLENGE_MARKERS entry in ``title`` or the head of ``content`` (where a wall shows it), or the
    _CHALLENGE_TITLES entry the title is, or None. The one test of "this page is a bot check": a live read, a
    cached read and a source whose page gave nothing (``page_challenge``) all ask it."""
    if (title or "").strip() in _CHALLENGE_TITLES:
        return (title or "").strip()
    head = f"{title or ''}\n{(content or '')[:1500]}"
    return next((m for m in _CHALLENGE_MARKERS if m in head), None)


def page_challenge(html: str) -> Optional[str]:
    """``challenge_marker`` of a page's HTML."""
    return challenge_marker(*_extract_text(html))


def _challenge_redirect(res: dict) -> Optional[str]:
    """The address a plain fetch was sent to that is a challenge page (a redirect hop or the final URL
    carrying a _CHALLENGE_MARKERS entry), or None."""
    hops = [h.get("to") or "" for h in (res.get("redirect_chain") or []) if isinstance(h, dict)]
    for target in [*hops, res.get("final_url") or ""]:
        if any(m in target for m in _CHALLENGE_MARKERS):
            return target
    return None


# Where a site sends a visitor who is not signed in (accounts.google.com/v3/signin/..., github.com/login).
_SIGN_IN_PATH = re.compile(r"/(?:log-?in|sign-?in|authwall)(?=[/.]|$)", re.I)


def _sign_in_redirect(url: str, res: dict) -> bool:
    """Whether a plain fetch ended on a sign-in page nobody asked for: the form came back, not the page."""
    ended = urlparse(res.get("final_url") or "").path
    return bool(_SIGN_IN_PATH.search(ended)) and not _SIGN_IN_PATH.search(urlparse(url).path)


def _site_readers(url: str) -> list[str]:
    """Names of OmniSeek's sources declared on ``url``'s site (upstreams.json), the ones to read it
    through when the site walls the generic read; [] when none is."""
    try:
        from omniseek.core import fetcher, upstreams
        return [a.name for a in fetcher.fetch_url_route(url)
                if getattr(a, "name", None) and upstreams.source_on_site(a.name, url, fetcher.backend_of(a.name))]
    except Exception as exc:  # noqa: BLE001 - naming a way round must never break the refusal
        logger.debug("web_fallback: no site readers for %s: %s", url, exc)
        return []


def challenge_reason(url: str, via: str, marker: str) -> str:
    """The reason a read refused as a bot check carries: blocked, by what, and which source to use."""
    readers = _site_readers(url)
    instead = (f"read it through the {', '.join(readers)} source instead (omniseek_read again once it is "
               f"healthy, or omniseek_search with sources={readers!r})" if readers
               else "no source of OmniSeek covers this site")
    return (f"blocked: the site answered an anti-bot challenge page, not the content (via={via}, shows "
            f"{marker!r}); {instead}")


def _jina_target_error(md: Optional[str]) -> Optional[int]:
    """The 4xx / 5xx status Jina's header block reports for the target, or None. Only the header block
    (before "Markdown Content:") is read, so an article quoting that line is not taken for one."""
    if not md:
        return None
    m = _JINA_TARGET_ERROR.search(md.split("Markdown Content:", 1)[0])
    return int(m.group(1)) if m and int(m.group(1)) >= 400 else None


def _is_known_walled_shell(url: str, title: str, content: str) -> bool:
    """Recognize verified XHS deep-link shells returned as successful HTML.

    These pages are not generic thin SPA pages: the static response is a large navigation shell,
    so the character threshold alone cannot detect the failure. Keep this check narrow and tied to
    the observed host/path/title markers so real articles are not judged by the fallback layer.
    """
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if not re.search(r"/(?:explore|discovery/item|search_result|mobile/question)/", path):
        return False
    clean_title = (title or "").strip().casefold()
    text = content or ""
    if "xiaohongshu.com" in host and clean_title == "小红书 - 你的生活兴趣社区".casefold():
        return True
    if "rednote.com" in host and clean_title == "rednote" and "channel_type=web_error_page" in text:
        return True
    return False


def _is_known_walled_deep_link(url: str) -> bool:
    """Return whether ``url`` belongs to a walled note route with a source adapter.

    A known walled deep link must never be sent to the generic web reader. If its adapter
    declines because the account is logged out, rate-limited, or the note is gone, returning
    a public login/error shell as ``source='web'`` is a false positive, not graceful fallback.
    """
    try:
        parsed = urlparse(url)
    except Exception:  # noqa: BLE001
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in {"muchong.com", "www.muchong.com", "emuch.net", "www.emuch.net"}:
        return bool(re.search(r"/t-\d+", parsed.path or ""))
    if host not in {"xiaohongshu.com", "www.xiaohongshu.com", "rednote.com", "www.rednote.com"}:
        return False
    return bool(re.search(r"/(?:explore|discovery/item|search_result|mobile/question)/", parsed.path or ""))


def _rejoin_after_body(soup) -> None:
    """Put the content libxml2 left outside <body> back into it, as an HTML5 parser (every browser)
    does. A stray </body> or </html> mid-page (a header template that closes its own document) makes
    lxml end <body> there and hang the rest of the page beside it, or under a second <html>; taking
    soup.body then reads only the part before the stray tag. gov.cn policy pages did this: one
    </html> after the site header, so the read was the 621-character header and not the document."""
    from bs4 import Doctype, Tag
    body = soup.body
    if body is None:
        return
    tail: list = []
    node = body
    while node is not None and node is not soup:
        tail.extend(node.next_siblings)
        node = node.parent

    def _move(n) -> None:
        if isinstance(n, Doctype) or (isinstance(n, Tag) and n.name == "head"):
            return
        if isinstance(n, Tag) and n.name in ("html", "body"):
            for c in list(n.children):
                _move(c)
            n.decompose()
        else:
            body.append(n.extract())

    for n in tail:
        _move(n)


def _extract_text(html: str) -> tuple[str, str]:
    """(title, markdown) from a static HTML page: OmniSeek's one whole-page extraction (this
    fallback and news_scraper's fetch_url both call it; a fragment of markup goes through
    normalize.html_fragment_text instead). Strips script/style, prefers <main>/<article>/<body>,
    drops nav/footer/aside inside it. Returns ('','') if bs4 is absent."""
    try:
        from bs4 import BeautifulSoup
    except Exception as exc:  # noqa: BLE001
        logger.warning("web_fallback: bs4 unavailable: %s", exc)
        return "", ""
    soup = BeautifulSoup(html, "lxml")
    _rejoin_after_body(soup)
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    title_el = soup.find(["h1"]) or soup.title
    title = title_el.get_text(strip=True) if title_el else ""
    main = soup.find("main") or soup.find("article") or soup.body or soup
    # Strip conventional chrome SCOPED TO main (borrowed idea: readability/ArchiveBox body isolation),
    # AFTER title capture so the h1/lede is never lost, and deliberately KEEPING <header> (article
    # headers carry the h1/lede). Effect: a JS shell whose nav/footer boilerplate inflated the char
    # count past _THIN_CHARS now drops below it -> correct escalation to the jina render, instead of
    # returning chrome as if it were the article (a silent-wrong). A real server-rendered article's body
    # dwarfs its in-main chrome, so it stays well above the threshold (no false escalation).
    for _t in main(["nav", "footer", "aside"]):
        _t.decompose()
    plain = re.sub(r"\n{3,}", "\n\n", main.get_text("\n", strip=True)).strip()
    # Return MARKDOWN (Document.content contract) not flattened text; markdown length >= plain
    # for real content, so the caller's _THIN_CHARS escalation gate keeps firing on SPA shells and at
    # worst pays one fail-safe Jina render. try/except falls back to plain on pathological HTML.
    try:
        text = strip_base64_images(html_to_md(str(main)))
    except Exception:  # noqa: BLE001 — markdownify can be picky; plain text is the safe fallback
        text = plain
    return title, text


def _is_json_type(ctype: str) -> bool:
    """``application/json`` or any ``+json`` structured-syntax type (RFC 6839), parameters aside."""
    media = ctype.split(";", 1)[0].strip().lower()
    return media == "application/json" or media.endswith("+json")


def _json_text(raw: str) -> str:
    """A JSON body as content: pretty-printed (2-space indent) when it parses, else as it came."""
    try:
        return json.dumps(json.loads(raw), indent=2, ensure_ascii=False)
    except ValueError:
        return raw


def _is_text_type(ctype: str) -> bool:
    """A ``text/*`` type that is not markup: the body is meant to be shown as it is, line breaks included
    (RFC 2046 4.1.3, text/plain). Run through the HTML extraction, a source file lost its indentation and
    everything that looks like a tag, and got its underscores escaped: 545 of the 2,569 pages read this
    way between 2026-11-27 and 2026-12-24 were files on GitHub's raw host."""
    media = ctype.split(";", 1)[0].strip().lower()
    return media.startswith("text/") and media not in ("text/html", "text/xml") and not media.endswith("+xml")


def _text_doc(url: str, res: dict, data_url: Optional[str] = None) -> Optional[Document]:
    """A safe_fetch answer that is plain text, as a document with the body untouched; None when it is not
    a 2xx text answer with something in it. ``data_url``: the address it came from when not ``url``."""
    ctype = (res["content_type"] or "").lower()
    if not (res["ok"] and 200 <= (res["status"] or 0) < 300 and _is_text_type(ctype) and (res["text"] or "").strip()):
        return None
    raw = {"url": url, "rendered_via": "data" if data_url else "plain", "format": "text", "content_type": ctype,
           "plain_chars": len(res["text"])}
    if data_url:
        raw["data_url"] = data_url
    return Document(source="web", source_id=url, url=url, title=url, content=res["text"],
                       tags=["web", "render:data" if data_url else "render:plain", "format:text"],
                       metadata={"raw": jsonsafe(raw)})


def _github_text_url(url: str) -> Optional[str]:
    """The plain-text address of what a github.com page shows, or None when it has none: a ``/blob/`` page's
    file on the raw host, a ``/commit/`` or ``/compare/`` page's message and diff as GitHub's own ``.patch``.
    The page itself is a viewer around that text: line numbers, buttons, the code as table cells."""
    p = urlparse(url)
    if (p.hostname or "").lower().rstrip(".") not in ("github.com", "www.github.com"):
        return None
    path = (p.path or "").rstrip("/")
    m = re.match(r"^/([^/]+/[^/]+)/blob/(.+)$", path)
    if m:
        return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}"
    if re.match(r"^/[^/]+/[^/]+/(?:commit/[0-9a-fA-F]{7,40}|compare/.+\.\..+)$", path) \
            and not path.endswith((".patch", ".diff")):
        return f"https://github.com{path}.patch"
    return None


def _jina_markdown(url: str) -> Optional[str]:
    """Fetch ``url`` through r.jina.ai (real headless Chrome to markdown). None on failure.
    Keyless free tier (20 RPM); we send no Authorization header (no key is wired)."""
    # Jina takes the target URL appended raw after the endpoint; it follows its own redirects.
    resp = http.get(_JINA_ENDPOINT + url, timeout=_JINA_TIMEOUT,
                    headers={"Accept": "text/plain", "X-Return-Format": "markdown"})
    if resp is None:
        return None
    md = (resp.text or "").strip()
    return md or None


# qwen.ai/blog?id=<id> (the Qwen team's blog) is a client-rendered page: its HTML holds only the title and
# the meta description (plain read 0 characters of body), and Jina's render of it came back empty
# (2026-12-09 14:24, "plain+jina both thin") or as another document the page links to (16:02, an
# 8-page "AI Models Report" PDF under the right title). The page's own script (qwen-ai-fe 0.0.95,
# js/p_blog-index.js) fills the body from one of two calls, read the same way here:
#   1. GET /api/v2/article/?language=<zh-CN|en-US>&path=<id>&type=qwen_ai -> {success, data: {title,
#      content: the whole post as rendered HTML}} (qwen3.5 and later posts);
#   2. a post the article service does not hold ({"success": false, ... "Article does not exist"}) is an
#      item of one of the page_config lists (GET /api/page_config?code=<list>), matched on its id (a
#      slug such as qwen3-next, or a 40-hex id such as 4074cca8... that the site's list links carry),
#      whose body is ``content`` (markdown), ``htmlLink`` (a rendered page) or ``tokenLinks`` (a JSON
#      list of the markdown parser's tokens on docs.qwenlm.ai; each top-level token's ``raw`` is its
#      source text, so their concatenation is the post's markdown).
# The script tries 2 only for the slugs it keeps in a list of older posts and maps some 40-hex ids to
# slugs from a table in its bundle; reading the lists directly needs neither (4074cca8... is the item's
# own id in research.latest-advancements-list, qwen3-next its id in research.research-list). The links
# an item names are followed only on the Qwen sites (``_qwen_owned``). Language: the read's requested
# language (fetcher.read_language) when it is zh or en, else en-US; a post with no text in that
# language is read in the other.
_QWEN_ARTICLE_API = "https://qwen.ai/api/v2/article/"
_QWEN_LIST_API = "https://qwen.ai/api/page_config"
_QWEN_LISTS = ("research.latest-advancements-list", "research.research-list", "news.news-list")


def _qwen_blog_id(url: str) -> Optional[str]:
    """The post id of a qwen.ai/blog?id=<id> address, or None for any other address."""
    from urllib.parse import parse_qs
    p = urlparse(url)
    if (p.hostname or "").lower().rstrip(".") not in ("qwen.ai", "www.qwen.ai"):
        return None
    if (p.path or "/").rstrip("/") != "/blog":
        return None
    post = (parse_qs(p.query).get("id") or [""])[0].strip()
    return post or None


def _data_get(url: str) -> tuple[Optional[object], str]:
    """GET a site's data call through the shared client and parse it as JSON: ``(data, "")`` or
    ``(None, why)`` (the failure itself is in the diag notes http records)."""
    data = http.get_json(url)
    return (data, "") if data is not None else (None, f"{url}: no JSON answer")


def _qwen_owned(link: str) -> bool:
    """A link from a qwen.ai answer is followed only on the Qwen sites (qwen.ai, qwenlm.ai)."""
    host = (urlparse(link).hostname or "").lower().rstrip(".")
    return urlparse(link).scheme == "https" and any(
        host == d or host.endswith("." + d) for d in ("qwen.ai", "qwenlm.ai"))


def _qwen_list_item(post: str) -> tuple[Optional[dict], list[str]]:
    from urllib.parse import urlencode
    why: list[str] = []
    for code in _QWEN_LISTS:
        data, err = _data_get(f"{_QWEN_LIST_API}?{urlencode({'code': code})}")
        if err:
            why.append(err)
            continue
        for item in data if isinstance(data, list) else []:
            if isinstance(item, dict) and str(item.get("id") or "") == post:
                return item, why
    return None, why


def _read_qwen_blog(url: str, post: str) -> Optional[Document]:
    from urllib.parse import urlencode
    from omniseek.core import fetcher  # local import: fetcher imports this module
    asked = (fetcher.requested_language() or "").lower()
    langs = ["zh-CN", "en-US"] if asked.startswith("zh") else ["en-US", "zh-CN"]
    why: list[str] = []
    title, content, data_url, lang = "", "", "", ""
    for lang in langs:
        data_url = f"{_QWEN_ARTICLE_API}?{urlencode({'language': lang, 'path': post, 'type': 'qwen_ai'})}"
        data, err = _data_get(data_url)
        art = data.get("data") if isinstance(data, dict) and data.get("success") else None
        if isinstance(art, dict) and (art.get("content") or "").strip():
            page_title, content = _extract_text(art["content"])
            title = art.get("title") or page_title
            break
        said = data.get("data") if isinstance(data, dict) else data
        why.append(err or f"{data_url}: {json.dumps(said, ensure_ascii=False)[:120]}")
    else:
        lang = ""
        item, list_why = _qwen_list_item(post)
        why.extend(list_why)
        if item is not None:
            title = item.get("title") or ""
            if (item.get("content") or "").strip():
                content, data_url = str(item["content"]), _QWEN_LIST_API
            else:
                data_url = str(item.get("htmlLink") or item.get("tokenLinks") or "")
                if not _qwen_owned(data_url):
                    why.append(f"list item {post!r} has no body and no link on the Qwen sites ({data_url[:120]!r})")
                elif item.get("htmlLink"):
                    html = http.get_text(data_url)
                    content = _extract_text(html)[1] if html else ""
                    if not html:
                        why.append(f"{data_url}: no answer")
                else:
                    tokens, err = _data_get(data_url)
                    if err:
                        why.append(err)
                    content = "".join(t.get("raw") or "" for t in tokens if isinstance(t, dict)) \
                        if isinstance(tokens, list) else ""
        else:
            why.append(f"id {post!r} is in none of the lists {', '.join(_QWEN_LISTS)}")
    content = strip_base64_images(content.strip())[:_MAX_CHARS]
    if not content:
        diag.note("web_fallback", url=url,
                  body="qwen.ai blog: the page's data calls gave no body (" + "; ".join(why)[:600] + ")")
        return None
    return Document(
        source="web", source_id=url, url=url, title=title or url, content=content,
        tags=["web", "render:data"],
        metadata={"raw": jsonsafe({"url": url, "rendered_via": "data", "data_url": data_url,
                                   "language": lang or None})},
    )


# (recognizer, reader): recognizer(url) gives the page's key or None; reader(url, key) reads it.
_SITE_DATA_READERS = ((_qwen_blog_id, _read_qwen_blog),)


def _is_http_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.hostname)
    except Exception:  # noqa: BLE001
        return False


def read_via_fallback(url: str) -> Optional[Document]:
    """Last-resort read for a URL no adapter claimed. Plain fetch; escalate to Jina if thin.
    Returns a Document(source='web') or None (None keeps omniseek_add_url matched=false)."""
    if not _is_http_url(url):
        return None  # only http(s); never let a file:// or odd scheme through
    if _is_known_walled_deep_link(url):
        diag.note(
            "web_fallback",
            url=url,
            body="known walled deep link was not claimed by its source adapter; generic web fallback refused",
        )
        return None
    if cache.cache_only():
        return None  # respect the single egress guard
    for recognize, read in _SITE_DATA_READERS:
        key = recognize(url)
        if key:
            return read(url, key)
    # No page cache of its own: its one caller (fetcher.fetch_url_with_reason) keeps successful reads in
    # the whole-URL read cache, and a second copy kept credential-bearing addresses on disk
    #.

    # Plain fetch through the SSRF-pinned per-hop fetcher (safeurl.safe_fetch), NOT the shared
    # follow-redirects pool: this URL is attacker-influenceable (no adapter claimed it), so EVERY
    # redirect hop is IP-pinned + re-validated (a user URL that 302s to 169.254.169.254 can no longer
    # be followed). safe_fetch already read + decoded + capped the body, so we take res["text"]
    # directly (no httpx.Response handling here). Keep the 30MB untrusted-read cap (http.MAX_BYTES)
    # so this changes ONLY the SSRF posture, not the body ceiling (safe_fetch's own default is 5MB).
    # max_redirects=20 preserves the OLD http.get ceiling (httpx's pooled default was 20, safe_fetch's
    # own default is 5): each of the 20 hops is still IP-pinned + revalidated, so a longer pinned chain
    # is safe and we do not silently reject a legitimate 6-to-20-hop redirect a real page reaches.
    text_url = _github_text_url(url)
    if text_url:
        doc = _text_doc(url, safeurl.safe_fetch(text_url, max_bytes=http.MAX_BYTES, max_redirects=20), text_url)
        if doc is not None:
            return doc  # else a binary, a private repository or no such file: the page says which
    res = safeurl.safe_fetch(url, max_bytes=http.MAX_BYTES, max_redirects=20)
    if not res["ok"] and res["blocked_reason"] == "rate_gate":
        # A declared upstream's gate (upstreams.json) did not admit the read in time. Escalating to
        # Jina would fetch the same URL through Jina's servers, around that upstream's published
        # limit, so stop here: nothing was sent, try again later.
        diag.note("web_fallback", url=url,
                  body="declared upstream gate did not admit the read in time; not escalating to Jina")
        return None
    if not res["ok"] and res["blocked_reason"] in _SSRF_REFUSE:
        # An SSRF-refused target (private_ip / bad_scheme / userinfo / bad_port): return None and do
        # NOT escalate to Jina. A benign failure (timeout / fetch_error / oversize / redirect_loop /
        # dns) is not in _SSRF_REFUSE, so it falls through to the Jina escalation like any other failure.
        diag.note("web_fallback", url=url,
                  body=f"refused untrusted target (safe_fetch blocked_reason="
                       f"{res['blocked_reason']}); not escalating to Jina")
        return None
    if not res["ok"] and res["blocked_reason"] in _NO_ANSWER and res["status"] is None:
        # Failed at the connection or TLS step (or the local resolver): the host machine's fake-ip proxy makes a
        # name that does not exist fail exactly like a broken network. Ask public DNS once; NXDOMAIN is
        # a settled answer (final: no Jina, no retry, not an upstream fault). Else the path below.
        chain = res.get("redirect_chain") or []
        gone = dns_absence.absent(urlparse(chain[-1]["to"] if chain else url).hostname or "")
        if gone:
            diag.note("web_fallback", url=url, body=gone, final=True)
            return None
    if res["ok"] and res["status"] and not counts_against_upstream(status=res["status"]):
        said = ("this page does not exist" if res["status"] in _NOT_THERE
                else "the request is wrong")
        diag.note("web_fallback", url=url,
                  body=f"HTTP {res['status']}: the server says {said}; not escalating to Jina")
        return None  # not there is a FAILURE, never content (and never cached)
    walled_at = _challenge_redirect(res)
    if walled_at:
        # Sent to a challenge page: what comes back (and a Jina render of the same URL) is the wall.
        marker = next(m for m in _CHALLENGE_MARKERS if m in walled_at)
        diag.note("web_fallback", url=url, body=challenge_reason(url, "plain", marker))
        return None  # a challenge wall is a FAILURE, never content (and never cached)
    if _sign_in_redirect(url, res):
        diag.note("web_fallback", url=url,
                  body="this page needs a login: the site answered with its sign-in page, not the content")
        return None
    plain_title, plain_text = "", ""
    # An answer that IS a bot check (Cloudflare's 403 「Just a moment...」 page, or one served with a 2xx): Jina is
    # still tried (its render gets through now and then), but when it brings back nothing usable this is the
    # reason, not "no readable text" (hansard.parliament.uk, whatdotheyknow.com and reformparty.uk
    # read as that, which hid a wall behind "the page is empty").
    plain_wall = None
    if res["ok"] and (res["status"] or 0) >= 400 and res["text"]:
        plain_wall = challenge_marker(*_extract_text(res["text"]))
    # Gate the plain-extract on a 2xx status. safe_fetch returns ok=True for ANY terminal (non-3xx)
    # response regardless of status class, so a 4xx/5xx carries an error page in res["text"]. The OLD
    # http.get called raise_for_status(), turning a 4xx/5xx into None -> thin -> Jina; without this
    # gate we would extract the error body and could return it as a source='web' doc, never trying
    # Jina. Treating only a 2xx body as content leaves plain_text empty on a non-2xx, so the _THIN_CHARS
    # trigger below escalates to Jina exactly like a raise_for_status failure.
    if res["ok"] and 200 <= (res["status"] or 0) < 300:
        ctype = (res["content_type"] or "").lower()
        if _is_json_type(ctype) and (res["text"] or "").strip():
            # JSON is data, not a page to render: the body IS the content. Jina would hand back a
            # rendering of it that no longer parses as JSON.
            raw = res["text"]
            doc = Document(
                source="web", source_id=url, url=url, title=url, content=_json_text(raw),
                tags=["web", "render:plain", "format:json"],
                metadata={"raw": jsonsafe({"url": url, "rendered_via": "plain", "format": "json",
                                           "content_type": ctype, "plain_chars": len(raw)})},
            )
            return doc
        doc = _text_doc(url, res)
        if doc is not None:
            return doc
        # Only HTML is extraction-worthy here; a PDF/binary is some other adapter's job
        # (pdf_source already claimed *.pdf earlier in the loop), so do not mis-handle it.
        if "html" in ctype or ctype == "" or ctype.startswith("text/"):
            plain_title, plain_text = _extract_text(res["text"])
            plain_wall = challenge_marker(plain_title, plain_text)
            if plain_wall:   # a bot check served with a 2xx: nothing of it is the page, its title neither
                plain_title, plain_text = "", ""

    via = "plain"
    title, content = plain_title, plain_text
    if _is_known_walled_shell(url, title, content):
        diag.note("web_fallback", url=url,
                  body="deep XHS URL resolved to a verified homepage/error shell, not note content")
        return None
    if len(plain_text) < _THIN_CHARS:
        # JS-wall / SPA shell (or a benign hard failure): escalate to the headless render, BUT never
        # launder a blocked target through Jina's server-side fetch. safe_fetch already refused an
        # SSRF-class target above; this is the belt-and-suspenders guard for the thin/benign-failure
        # path (security_block_reason is None for a dns miss, matching the "benign" fall-through).
        if _netguard.security_block_reason(url) is not None:
            diag.note("web_fallback", url=url,
                      body="thin plain read but URL is SSRF-blocked; not escalating to Jina")
            return None  # genuinely nothing we may safely fetch
        md = _jina_markdown(url)
        err = _jina_target_error(md)
        if err is not None:
            diag.note("web_fallback", url=url,
                      body=(challenge_reason(url, "plain", plain_wall) if plain_wall else
                            f"the Jina render is an error page (the target answered HTTP {err}), not content"))
            return None  # an error page is a FAILURE, never content (and never cached)
        if md and len(md) > len(plain_text):
            via, content = "jina", md[:_MAX_CHARS]
            if not title:
                # Rest of the "Title:" line only: \s* after the colon crossed the line break, so an
                # empty title took the next header line ("URL Source: ...") as the title.
                m = re.match(r"\s*Title:(.*)", md)
                if m:
                    title = m.group(1).strip()

    if not content:
        if plain_wall:
            why = challenge_reason(url, "plain", plain_wall)
        elif res["status"] is None:
            why = (f"{urlparse(url).hostname} could not be reached: "
                   f"{_NO_ANSWER_SAYS.get(res['blocked_reason'], res['blocked_reason'])}; "
                   "r.jina.ai, asked next, brought nothing back either")
        else:
            why = (f"no readable text (HTTP {res['status']}"
                   + (f", {res['blocked_reason']}" if res["blocked_reason"] else "")
                   + "): the page read directly has none, and r.jina.ai's render of it brought nothing back")
        diag.note("web_fallback", url=url, body=why)
        return None  # genuinely nothing: keep matched=false, never a fake empty doc

    head = f"{title}\n{content[:1500]}"
    marker = challenge_marker(title, content)
    if marker:
        diag.note("web_fallback", url=url, body=challenge_reason(url, via, marker))
        return None  # a challenge wall is a FAILURE, never content (and never cached)

    # A thin page carrying a known error screen IS that screen. For a Jina render the body is what
    # follows its header block, so a long URL or a Warning line there does not count as body.
    body = content.split("Markdown Content:", 1)[-1] if via == "jina" else content
    screen = next((m for m in _ERROR_SCREEN_MARKERS if m in head), None)
    if screen and len(body.strip()) < _THIN_CHARS:
        diag.note("web_fallback", url=url,
                  body=f"refused an error screen, not the page (via={via}, shows {screen!r}): "
                       f"the page failed to load, so there is no content to return")
        return None  # a failed load is a FAILURE, never content (and never cached)

    doc = Document(
        source="web",
        source_id=url,
        url=url,
        title=(title or url),
        content=content,
        tags=["web", f"render:{via}"],
        metadata={"raw": jsonsafe({"url": url, "rendered_via": via,
                                   "plain_chars": len(plain_text)})},
    )
    return doc

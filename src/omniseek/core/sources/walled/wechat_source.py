"""微信公众号 (WeChat Official Accounts) adapter.

Two-layer architecture:
- **Layer A (this file's primary path)**: single-URL fetch via direct HTTP.
  `https://mp.weixin.qq.com/s/<id>` URLs are publicly accessible without
  login. OmniSeek can fetch any specific article a user passes in.

- **Layer B (search/discovery via an RSS bridge)**: this adapter's `search()`
  reads RSS feeds produced by a WeChat-reading bridge. The free hosted
  wechat2rss.xlab.app covers the popular accounts with zero setup and is what
  the default feed set uses; an operator who needs niche 公众号 can instead
  self-host wewe-rss with their own 微信读书 account, see
  docs/wewe-rss-self-host.md.

For OmniSeek's use cases, Layer A covers the 80% case (user reads 微信 daily,
shares interesting article URLs). Layer B adds proactive monitoring.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from html import unescape
from typing import Optional
from urllib.parse import urlparse, parse_qs

import httpx
from bs4 import BeautifulSoup

import anyio

from omniseek.core import auth, cache, diag, fetcher, http, relevance
from omniseek.core.sources._base import SourceBase
from omniseek.core.normalize import Document, html_to_md, jsonsafe, to_utc

logger = logging.getLogger(__name__)

# A modern desktop browser UA — mp.weixin.qq.com sometimes returns mobile
# layout for "WeChat client" UA, so we explicitly identify as a desktop browser.
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
)
FETCH_TIMEOUT = 25

# Layer B (search/discovery) — uses wechat2rss.xlab.app's free aggregator for
# the popular AI accounts. wewe-rss self-host is supported but optional (only
# needed for accounts wechat2rss doesn't index).
#
# wechat2rss is a community-run service that polls listed accounts and exposes
# RSS for free. Has covered all major AI/research accounts since 2023.
# (Source: https://wechat2rss.xlab.app/list/list)
DEFAULT_WECHAT2RSS_FEEDS = [
    # 高价值 AI/ML 学术号（wechat2rss 已收录，零维护）
    ("PaperWeekly", "https://wechat2rss.xlab.app/feed/3be891c2f4e526629ab055a297cc2cd6c1f0a563.xml"),
    ("机器之心", "https://wechat2rss.xlab.app/feed/51e92aad2728acdd1fda7314be32b16639353001.xml"),
    ("量子位", "https://wechat2rss.xlab.app/feed/7131b577c61365cb47e81000738c10d872685908.xml"),
    ("新智元", "https://wechat2rss.xlab.app/feed/ede30346413ea70dbef5d485ea5cbb95cca446e7.xml"),
    # AI寒武纪：wechat2rss 未收录，已通过 wewe-rss 自部署订阅（见 credentials/wechat.json）
]

# Optional: Layer B alternative (self-hosted wewe-rss). Only needed for accounts
# wechat2rss doesn't index (e.g., 学术志, 科研圈). See docs/wewe-rss-self-host.md.
auth.register_template(
    "wechat",
    {
        "_comment": "OPTIONAL. wechat2rss feeds for 3 default accounts are hardcoded. Add more accounts here either by adding to wechat2rss_extra_feeds (URLs from wechat2rss.xlab.app/list/list) OR by setting up wewe-rss locally.",
        "wechat2rss_extra_feeds": [
            # Example: ["学术写作公众号名", "https://wechat2rss.xlab.app/feed/<hash>.xml"]
        ],
        "wewerss_base_url": "",
        "wewerss_auth_code": "",
        "wewerss_subscribed_feed_ids": [],
    },
)


def _wx_canon(url: str) -> str:
    """The stable mp.weixin ARTICLE identity of a url, for cache keys + dedup: the /s/<hash> permalink
    path, or the (__biz,mid,idx,sn) tuple, with tracking params (scene / chksm / sessionid / ...) dropped.
    A non-wechat / opaque url passes through unchanged, so it is safe to call on any url."""
    if not url:
        return url
    p = urlparse(url)
    q = parse_qs(p.query)
    wid = p.path if p.path.startswith("/s/") else "&".join(
        f"{k}={q.get(k, [''])[0]}" for k in ("__biz", "mid", "idx", "sn") if k in q)
    return wid or url


def _wx_source_id(url: str) -> str:
    """The article's source_id. recall keys documents by (source, source_id) (UNIQUE in
    recall/store.py), so this must name the ARTICLE, not the URL shape: a /s/<id> link keeps its id,
    a long /s?__biz=... link takes _wx_canon's __biz/mid/idx/sn key, so one article shared with
    different tracking params (scene, chksm, sharer_shareinfo, ...) gets one source_id. The old rule
    took the last path segment, which gave every long link the source_id "s": one shared row."""
    path = urlparse(url).path
    if path.startswith("/s/"):
        return path.split("/")[-1] or url
    return _wx_canon(url)


# Why a fetch declined. The fetcher prefixes the adapter name, so omniseek_read reports "wechat: <reason>";
# the daily digest keys on these to tell "retry later" from "give up".
_REASON_CAPTCHA = ("interactive captcha (WeChat demands human verification from this egress; "
                   "seen on share links without chksm)")


# The fields a picture post keeps in its page script (see _parse_picture_post).
_PICTURE_CAPTION = re.compile(r"content_noencode: '((?:[^'\\]|\\.)*)'", re.S)
_PICTURE_URL = re.compile(r"cdn_url: '([^']+)',\s*width:")
_PICTURE_ACCOUNT = re.compile(r"nick_name: '((?:[^'\\]|\\.)*)'")
_PICTURE_POSTED = re.compile(r"ori_create_time: '(\d{9,})'")


def _js_text(literal: str) -> str:
    """The text of a JavaScript string literal's inside: \\xHH, \\uHHHH, \\n, \\t, \\r and \\<char> undone."""
    def undo(m: re.Match) -> str:
        esc = m.group(1)
        if len(esc) > 1:
            return chr(int(esc[1:], 16))
        return {"n": "\n", "t": "\t", "r": "\r"}.get(esc, esc)
    return re.sub(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|.)", undo, literal, flags=re.S)


def _status_page_reason(html: str) -> str:
    """Name WeChat's own answer for a page that carries no article body.

    Measured 2026-09-25, all three HTTP 200 with no #js_content and no og:title:
    - deleted: a static .weui-msg__title reading 该内容已被发布者删除 (entry script error.*.js);
    - privacy: an EMPTY Vue shell whose entry script is private.*.js. The sentence the reader sees
      (根据作者隐私设置，无法查看该内容) exists only inside that script, never in the HTML, so the
      script name is the only handle. That is WeChat's build naming and can change without notice;
      a renamed bundle falls through to the generic reason below, not to a wrong one;
    - anything else: the generic reason, carrying the .weui-msg__title text when there is one.
    """
    soup = BeautifulSoup(html, "lxml")
    title_el = soup.select_one(".weui-msg__title")
    title = title_el.get_text(strip=True) if title_el else ""
    if "删除" in title:
        return f"article deleted by the publisher ({title})"
    if soup.select_one('script[src*="/private."]') is not None:
        return "blocked by the author's privacy setting"
    return f"no article body (WeChat status page: {title or 'no title'})"


class WechatAdapter(SourceBase):
    name = "wechat"
    needs_credentials = False  # Layer A needs no creds; Layer B is optional
    stability = "scrape"   # public article pages, no login, no browser, although this file is in walled/
    explicit_only = ("reads one WeChat article by its address; its search covers only the accounts an RSS bridge "
                     "follows, so it is asked by name")
    # This adapter OWNS mp.weixin.qq.com (the zhihu / xiaomuchong / youtube pattern). Without the
    # declaration a declined article fell through to the generic web renderer (plain fetch, then
    # Jina), whose "anti-bot challenge (via=jina)" verdict replaced this adapter's real reason: on
    # 2026-09-25 a deleted article, two privacy-restricted ones and six captchas all read the same.
    fetch_url_class = "fulltext"
    fetch_url_hosts = ("mp.weixin.qq.com",)
    # A network error is retried once (see fetch_url), so one decline can take two FETCH_TIMEOUTs
    # plus the parse. The fetcher's default per-adapter bound (30s) would cut the retry off and drop
    # its reason, so the bound covers both attempts.
    fetch_timeout = 2 * FETCH_TIMEOUT + 5.0
    description = "微信公众号: single-URL fetch (mp.weixin.qq.com/s/<id>); discovery via wewe-rss (Layer B)"

    # ─────────────────────────────────────────────────────────────────
    # Layer A: single-URL fetch (works immediately, no extra setup)
    # ─────────────────────────────────────────────────────────────────

    async def afetch_url(self, url: str) -> Optional[Document]:
        if "mp.weixin.qq.com" not in (urlparse(url).hostname or ""):
            return None
        # the article read and its parse are the sync code this source shares with its search: a worker thread
        return await anyio.to_thread.run_sync(self._read_url, url, limiter=fetcher._LEGACY_LIMITER)

    def _read_url(self, url: str) -> Optional[Document]:
        host = urlparse(url).hostname or ""
        # Accept mp.weixin.qq.com (canonical) and mp.weixin.qq.com.cn (rare)
        if "mp.weixin.qq.com" not in host:
            return None

        # Canonical article identity (see _wx_canon): the same article under different tracking params
        # shares ONE cache row instead of re-fetching per variant.
        key = cache.make_key("wechat", "fetch", _wx_canon(url))
        cached = cache.get_once(key)
        if cached is not None:
            return Document.model_validate(cached)

        # Every decline below leaves one diag record; the fetcher turns it into the reason omniseek_read
        # returns ("wechat: ..."). This adapter owns its host, so that reason is the whole story: the
        # URL is no longer handed to the generic web fallback.
        for attempt in (1, 2):
            try:
                resp = http.direct(
                    "GET", url,
                    headers={"User-Agent": DEFAULT_UA, "Accept": "text/html,application/xhtml+xml"},
                    timeout=FETCH_TIMEOUT,
                    follow_redirects=True,
                )
                resp.raise_for_status()
                break
            except httpx.TransportError as exc:
                # A network error (timeout, reset, refused) is the one transient failure, so it gets
                # one retry. A captcha or a status page is WeChat's actual answer and is never retried.
                logger.warning("WeChat fetch failed for %s: %s", url, exc)
                if attempt == 2:
                    diag.note("wechat.fetch_url", url=url, body=f"network error: {type(exc).__name__}")
                    return None
            except Exception as exc:  # noqa: BLE001
                logger.warning("WeChat fetch failed for %s: %s", url, exc)
                diag.note("wechat.fetch_url", url=url, exc=exc)
                return None

        # Anti-bot. WeChat has more than one block form and the newer ones do NOT
        # carry the old in-page markers: a rate-limited fetch is 302'd to
        # /mp/wappoc_appmsgcaptcha, which returns HTTP 200 and a well-formed page
        # with ~40 visible characters of page furniture. Checking only the body text
        # made that land in _parse_article, miss every selector, and return None,
        # i.e. a block was indistinguishable from a parse failure. The redirect
        # target is the reliable signal; the in-page markers stay as a fallback.
        final_url = str(resp.url)
        if "wappoc_appmsgcaptcha" in final_url or "/mp/verifyuser" in final_url:
            logger.warning("WeChat anti-bot captcha for %s (landed on %s)", url, final_url)
            diag.note("wechat.captcha", url=url, body=_REASON_CAPTCHA)
            return None

        html = resp.text
        if "环境异常" in html or "verify_msg" in html:
            logger.warning("WeChat returned anti-bot verification page for %s", url)
            diag.note("wechat.captcha", url=url, body=_REASON_CAPTCHA)
            return None

        doc = self._parse_article(url, html)
        if doc is None:
            diag.note("wechat.status_page", url=url, body=_status_page_reason(html))
            return None
        cache.set(key, doc.model_dump(mode="json"), ttl=7 * 86400)
        return doc

    @staticmethod
    def _parse_article(url: str, html: str) -> Optional[Document]:
        soup = BeautifulSoup(html, "lxml")

        # ── Title ──
        # Modern WeChat articles use #activity-name or meta og:title
        title_el = soup.select_one("#activity-name, h1.rich_media_title, h2#activity-name")
        title = title_el.get_text(strip=True) if title_el else ""
        if not title:
            og = soup.select_one('meta[property="og:title"]')
            title = og.get("content", "").strip() if og else "(no title)"

        # ── Author (公众号 name + author name) ──
        # .rich_media_meta_text holds metadata; .rich_media_meta_link is author
        account_el = soup.select_one("#js_name, .rich_media_meta_link[href*='profile']")
        account = account_el.get_text(strip=True) if account_el else None

        author_el = soup.select_one("#meta_content .rich_media_meta_text, .rich_media_meta_nickname")
        author_name = author_el.get_text(strip=True) if author_el else None

        # Compose author string: prefer account; fall back to author_name
        author = account or author_name

        # ── Publish date ──
        date = None
        date_el = soup.select_one("#publish_time, em.rich_media_meta_text[id='publish_time']")
        if date_el:
            date = to_utc(date_el.get_text(strip=True).replace("/", "-"))
        if not date:
            # WeChat also embeds publish time in a JS variable; try meta
            pub_meta = soup.select_one('meta[property="article:published_time"]')
            if pub_meta and pub_meta.get("content"):
                date = to_utc(pub_meta["content"])

        # ── Body ──
        # Article body is in #js_content (the canonical container)
        body_el = soup.select_one("#js_content, .rich_media_content")
        if body_el is None:
            # Not every mp.weixin.qq.com/s/ page is a 图文 article. WeChat's
            # short-form posts (微信「短内容」) have NO body container at all: the
            # entire post is carried in og:title, and #activity-name / #js_name /
            # #publish_time are absent too. Returning None here made omniseek_read fall
            # through to the generic web fetcher, which yields only page furniture
            # ("知道了 / 微信扫一扫 / 分享 / 收藏") and no post text.
            # A picture post (图片消息: a few pictures plus a caption) has no container either; its
            # og:title is a real, often short, headline, so it is tried first.
            return WechatAdapter._parse_picture_post(url, html, soup) or WechatAdapter._parse_short_post(url, soup)

        # Clean up: remove script/style/img placeholders
        for unwanted in body_el.select("script, style, .qr_code_pc_outer, .reward_area"):
            unwanted.decompose()

        # Replace lazy-load image src
        for img in body_el.select("img[data-src]"):
            real_src = img.get("data-src")
            if real_src:
                img["src"] = real_src

        try:
            body_md = html_to_md(str(body_el))
        except Exception:  # noqa: BLE001
            body_md = body_el.get_text("\n", strip=True)

        # ── Source ID from URL ──
        # URL: https://mp.weixin.qq.com/s/<id> or with __biz=...&mid=...&idx=...; recall's upsert key
        # is (source, source_id), so one article must map to one id (see _wx_source_id)
        source_id = _wx_source_id(url)

        return Document(
            source="wechat",
            source_id=source_id,
            url=url,
            title=title,
            content=body_md or "",
            author=author,
            date=date,
            metadata={
                "account_name": account,
                "author_name": author_name,
                "raw": jsonsafe(str(body_el)),
            },
        )

    @staticmethod
    def _parse_picture_post(url: str, html: str, soup: BeautifulSoup) -> Optional[Document]:
        """Build a document for a WeChat picture post (图片消息, item_show_type 8).

        Measured 2026-12-22 on /s/xdHGAZnNLyynPLf38Z26GA: HTTP 200, no #js_content element, the
        caption is the script string content_noencode (an HTML fragment, newlines kept), the pictures
        are picture_page_info_list. In each picture's object the picture's own cdn_url is the one
        followed by width; watermark_info and share_cover carry other copies of it.

        Returns None when the page has no picture list or no caption, so a short post and a status
        page are judged as before.
        """
        start = html.find("picture_page_info_list: [")
        caption = _PICTURE_CAPTION.search(html)
        if start < 0 or caption is None:
            return None
        end = html.find("locationlist:", start)
        pictures = [unescape(_js_text(m)) for m in
                    _PICTURE_URL.findall(html[start:end if end > 0 else start + 200_000])]
        body = _js_text(caption.group(1)).strip()
        if not pictures or not body:
            return None

        og = soup.select_one('meta[property="og:title"]')
        account = _PICTURE_ACCOUNT.search(html)
        account_name = _js_text(account.group(1)).strip() if account else ""
        posted = _PICTURE_POSTED.search(html)
        text = html_to_md(body.replace("\n", "<br>"))
        shown = "\n".join(f"![图 {n}]({src})" for n, src in enumerate(pictures, 1))
        return Document(
            source="wechat",
            source_id=_wx_source_id(url),  # one id per article, whatever the share params (recall key)
            url=url,
            title=(og.get("content") or "").strip() if og else "(no title)",
            content=f"{text}\n\n{shown}",
            author=account_name or None,
            date=to_utc(int(posted.group(1))) if posted else None,
            media=pictures,
            metadata={
                "account_name": account_name or None,
                "author_name": None,
                "post_kind": "picture",  # distinguishes 图片消息 from a 图文 article and 短内容
            },
        )

    @staticmethod
    def _parse_short_post(url: str, soup: BeautifulSoup) -> Optional[Document]:
        """Build a document for a WeChat short-form post (微信「短内容」).

        These pages carry no article body: og:title holds the WHOLE post, with
        paragraph breaks escaped as the two characters backslash-n. The first line
        doubles as the headline. Anything else on the page is furniture.

        Returns None when og:title is missing or too thin to be a real post, so a
        genuinely broken page still fails honestly instead of yielding a stub.
        """
        og = soup.select_one('meta[property="og:title"]')
        raw = (og.get("content") or "").strip() if og else ""
        if not raw:
            return None

        # og:title escapes newlines literally; restore them so paragraphs survive.
        text = raw.replace("\\n", "\n").replace("\\x0a", "\n").strip()
        if len(text) < 40:
            # Too short to distinguish a real micro-post from a stub/error page.
            return None

        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        title = lines[0] if lines else "(no title)"

        author_meta = soup.select_one('meta[name="author"]')
        author = (author_meta.get("content") or "").strip() if author_meta else None

        source_id = _wx_source_id(url)  # one id per article, whatever the share params (recall key)

        return Document(
            source="wechat",
            source_id=source_id,
            url=url,
            title=title,
            content=text,
            author=author or None,
            date=None,
            metadata={
                "account_name": author or None,
                "author_name": author or None,
                "post_kind": "short",  # distinguishes 短内容 from a 图文 article
            },
        )

    # ─────────────────────────────────────────────────────────────────
    # Layer B: discovery via wewe-rss (stub until setup is complete)
    # ─────────────────────────────────────────────────────────────────

    def _all_feeds(self) -> list[tuple[str, str]]:
        """Return [(account_name, feed_url), ...] from defaults + user config."""
        feeds = list(DEFAULT_WECHAT2RSS_FEEDS)
        creds = auth.load("wechat") or {}
        # User-added wechat2rss feeds
        for entry in creds.get("wechat2rss_extra_feeds") or []:
            if isinstance(entry, list) and len(entry) == 2:
                feeds.append((str(entry[0]), str(entry[1])))
        # wewe-rss self-hosted feeds (if configured)
        wewerss_base = creds.get("wewerss_base_url")
        for fid in creds.get("wewerss_subscribed_feed_ids") or []:
            if wewerss_base:
                feeds.append((f"wewerss:{fid}", f"{wewerss_base.rstrip('/')}/feeds/{fid}.atom"))
        return feeds

    def search(self, query: str, limit: int = 10) -> list[Document]:
        """Search across WeChat 公众号 RSS feeds.

        Sources are (in order): wechat2rss.xlab.app feeds for the popular
        AI accounts (hardcoded defaults), plus any user-added feeds in
        <credentials>/wechat.json (wechat2rss extras OR wewe-rss
        self-hosted).

        The feeds are pulled CONCURRENTLY. They are independent documents, and once an operator
        adds a self-hosted wewe-rss base they are not even on the same host as the wechat2rss
        defaults, so a serial loop made this drill cost the SUM of every feed. There is no asyncio
        here (this source is sync-only, it has no ``asearch`` twin), so the fan-out is a thread pool,
        the same shape gov_open_data and feishu_jobs use, and the same one the shared RSS layer
        already applies to its own feed set.

        Each task runs under a COPIED contextvars Context (the house pattern): the per-request cache
        flags (fresh / cache_only) ride contextvars, so a bare thread would silently drop them and
        serve stale cache to a request that explicitly asked for fresh data.

        Order is preserved: ``ex.map`` keeps input order, so entries still enter the pool feed by
        feed in ``_all_feeds()`` order, which is what the STABLE score sort below falls back on for
        ties. A feed that fails is still skipped with its partial entries kept, and an
        every-feed-failed run still falls through to the sogou breadth merge.
        """
        key = cache.make_key("wechat", "search", query, limit)
        cached = cache.get_once(key)
        if cached is not None:
            return [Document.model_validate(d) for d in cached]

        import feedparser
        from omniseek.core.sources.scrape._rss import entry_to_document, _DictAsObj

        def _one(feed: tuple[str, str]) -> list[tuple[str, str, dict]]:
            account_name, feed_url = feed
            out: list[tuple[str, str, dict]] = []
            try:
                resp = http.direct(
                    "GET", feed_url,
                    timeout=20,
                    headers={
                        "User-Agent": DEFAULT_UA,
                        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
                    },
                    follow_redirects=True,
                )
                resp.raise_for_status()
                parsed = feedparser.parse(resp.content)
                # For wewe-rss feeds, the placeholder account_name is "wewerss:<id>".
                # The real 公众号 name is in <feed><title>...</title></feed>.
                # Pull it so docs display "AI寒武纪" instead of "wewerss:MP_WXS_xxx".
                if account_name.startswith("wewerss:"):
                    real_title = getattr(parsed.feed, "title", "") if parsed.feed else ""
                    if real_title:
                        account_name = real_title
                for e in parsed.entries:
                    out.append((account_name, feed_url, dict(e)))
            except Exception as exc:  # noqa: BLE001
                logger.debug("WeChat feed %s (%s) failed: %s", account_name, feed_url, exc)
            return out

        all_entries: list[tuple[str, str, dict]] = []
        feeds = self._all_feeds()
        if feeds:
            contexts = [copy_context() for _ in feeds]
            with ThreadPoolExecutor(max_workers=min(len(feeds), 8)) as ex:
                for entries in ex.map(lambda ctx, f: ctx.run(_one, f), contexts, feeds):
                    all_entries.extend(entries)

        # Rank title (3x) + summary through OmniSeek's one text scorer. Counting each \w+ run as an exact
        # substring read a Chinese query typed without spaces as ONE word, so 「强化学习机器人」 matched no
        # entry at all; relevance reads a Chinese run as its two-character pieces (see relevance.py).
        # A query with no scorable term keeps every entry, in feed order (the stable sort).
        scores = relevance.field_scores(
            [[(e.get("title") or "", 3.0), (e.get("summary") or "", 1.0)] for _, _, e in all_entries], query)
        keep_all = not relevance.query_terms(query or "")
        scored = [(score, account_name, feed_url, entry)
                  for score, (account_name, feed_url, entry) in zip(scores, all_entries)
                  if keep_all or score > 0.0]
        scored.sort(key=lambda x: x[0], reverse=True)

        docs: list[Document] = []
        for score, account_name, feed_url, entry in scored[:limit]:
            doc = entry_to_document(_DictAsObj(entry), "wechat", feed_url)
            if doc:
                # Override author with the account name (more useful than RSS author field)
                doc.author = account_name
                docs.append(doc)

        # "搜更多": the RSS layer only MONITORS a small set of subscribed 公众号, so a broad query yields
        # few hits. When thin, merge in sogou_weixin's whole-corpus 公众号 article search (deduped by the
        # canonical mp.weixin article id) so a single `wechat` drill returns BOTH the monitored-account
        # hits AND the broad index. sogou_weixin is its own explicit_only source; this reuses it as the
        # breadth layer. Best-effort: if sogou is absent or errors, wechat still returns its RSS hits.
        if query and len(docs) < limit:
            try:
                from omniseek.core.fetcher import get_adapter
                sog = get_adapter("sogou_weixin")
                if sog is not None:
                    seen = {_wx_canon(d.url) for d in docs}
                    for sd in sog.search(query, limit - len(docs)):
                        c = _wx_canon(sd.url or "")
                        if c and c not in seen:
                            seen.add(c)
                            docs.append(sd)
                            if len(docs) >= limit:
                                break
            except Exception as exc:  # noqa: BLE001 — breadth is best-effort; the RSS hits still stand
                logger.debug("wechat sogou-breadth merge failed: %s", exc)

        cache.set(key, [d.model_dump(mode="json") for d in docs], ttl=900)
        return docs

    def health_check(self) -> tuple[bool, str]:
        # Layer A is always healthy if the network is up — probe a known URL pattern
        # by HEAD-fetching the WeChat homepage
        try:
            resp = httpx.get("https://mp.weixin.qq.com/", headers={"User-Agent": DEFAULT_UA}, timeout=8)
            layer_a = resp.status_code in (200, 302)
        except Exception:  # noqa: BLE001
            layer_a = False

        # Layer B = the wechat2rss 公众号 feeds (4 hardcoded defaults incl 新智元, +
        # any user-added wechat2rss/wewe-rss). It's ALWAYS active (no config needed) —
        # probe the first feed for liveness. (Earlier this only checked the OPTIONAL
        # self-hosted wewe-rss, so it wrongly reported "Layer B not configured".)
        feeds = self._all_feeds()
        layer_b_ok = False
        if feeds:
            try:
                r = http.direct("GET", feeds[0][1], headers={"User-Agent": DEFAULT_UA}, timeout=8,
                                follow_redirects=True)
                layer_b_ok = r.status_code == 200
            except Exception:  # noqa: BLE001
                layer_b_ok = False

        if layer_a and layer_b_ok:
            return True, f"OK (Layer A + Layer B: {len(feeds)} 公众号 feeds via wechat2rss)"
        if layer_a:
            # "degraded" is the marker source-health reads (infra_jobs.run_source_health): Layer B
            # going dark fires 源降级 once. Nothing else watches the wechat2rss feeds.
            return True, f"OK (degraded; Layer A; Layer B {len(feeds)} feeds unreachable)"
        return False, "WeChat unreachable"


from omniseek.core.fetcher import register_adapter

register_adapter(WechatAdapter())

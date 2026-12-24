"""微信公众号 (WeChat official-account) keyword search via Sogou's WeChat vertical.

WHY (the razor — UNWALL): 公众号 articles are a massive corpus of Chinese first-hand /
specialist writing (行业号 industry analysis, 学院/官方号, niche expertise, 经验贴) that
Google does NOT index at all — mp.weixin.qq.com is closed to general crawlers. OmniSeek's
other wechat source (wewe-rss) only follows a handful of SUBSCRIBED accounts; it cannot
SEARCH the whole 公众号 space by keyword. Sogou's WeChat search is the one free, no-login index
over all 公众号 articles, so this adapter UNWALLs Chinese hidden knowledge the open web can't
reach. (Proven 2026-06-18: a person's 暨大 公众号 footprint was findable ONLY via Sogou Weixin,
never Google.)

SHAPE: anti-bot HTML scrape with a BESPOKE curl_cffi session (browser-impersonated TLS;
the shared http.py helper is bypassed on purpose — its docstring carves out anti-bot
sources). One GET per search, no per-result requests: the page links each article directly.

RELIANCE MAP (what this depends on, and where it moves from):
  * endpoint: GET https://www.sogou.com/iweixin?tab=weixin_vertical&query=<q>&s_from=result_up, the
    action of the search form on https://weixin.sogou.com/ (read the form there when this breaks).
  * page: a Next.js (React) page streamed server-side; each result is an ``article.result-card``
    (inside a hidden ``div#S:<n>`` that the page script swaps into the ``ol.results.js-results`` list,
    document order is rank order). A query with no articles renders the client component
    ``VerticalNoResult`` instead of cards (its name is in the page's flight data, ``self.__next_f``). Since
    2026-12-02 some queries get a server-rendered 「抱歉，没有找到相关网页」 block (one ``div.result-card`` in
    ``main#pc-search-results``) that is no answer about the articles: 科技, 强化学习数据 and 大模型 强化学习 got it every
    time they were asked, 人工智能 and 大语言模型智能体 got their cards minutes apart. Raised as SogouNothing. In a card: the title link ``a[data-log*='"linkid":"title"']`` (its href is the article),
    the snippet ``p`` inside the ``"linkid":"summary"`` link, and two ``span.text-yb-caption`` (公众号
    name, date as YYYY-MM-DD or a relative 「N天前」).
  * links: http://mp.weixin.qq.com/s?__biz=..&mid=..&idx=..&sn=.. (permanent), or a Sogou-signed
    http://mp.weixin.qq.com/s?src=11&timestamp=..&signature=.. (temporary; opening it from OmniSeek's exit
    lands on WeChat's captcha page mp/wappoc_appmsgcaptcha, so it is not resolved here, and
    metadata.permanent_url says which kind a document has).
  * wall: Sogou's captcha is a redirect to https://www.sogou.com/captcha/?...&antip=... (earlier
    /antispider/?from=...), text 「此验证码用于确认这些请求是您的正常行为」. The WeChat vertical also
    answers its own URL with no result list and its rate-limit placeholder: the client component
    ``LoginRequiredPlaceholderPc`` (``...Wap`` on mobile) with a ``code`` of ``429_outer`` (the browser
    then shows 「请登录后继续查看内容」 and a login button), ``429_user`` (「请求过于频繁，请过会儿再尝试～」)
    or ``429_inner`` (「当前请求量较大，请稍后再试。」); the title is computed in the browser from the code
    (``getRateLimitTitle`` in the page's JS chunk), so the server HTML carries the component name and
    the code, not the sentence. All of these raise SogouBlocked naming which. A normal result page also
    contains the word ``antispiderToken``, so the check is the final URL, the placeholder and those
    phrases, never the bare word.

REPAIR TRAIL:
  * 2026-12-01: every query came back with 0 results and a diagnostic of "empty with no captured egress
    failure". The old endpoint https://weixin.sogou.com/weixin?type=2&query=... now answers HTTP 200 with
    an empty text/plain body (server stgw) for every query, while weixin.sogou.com's own search form posts
    to www.sogou.com/iweixin. Moved to that endpoint and its markup (the old ``ul.news-list li`` cards
    and the /link?url= redirects resolved per result are gone). A 200 that is not a result page (empty
    body, or no result list) now raises SogouPageChanged, and a captcha or the login wall raises
    SogouBlocked, so neither reads as "no articles exist" again.

FALLBACK (2026-12-02): when Sogou withholds an answer (SogouBlocked, SogouNothing, SogouPageChanged), the shared
web-search backend is asked for ``site:mp.weixin.qq.com <query>`` (its first half is our relay's native web
search, about 1 s, 8 articles for each of three Chinese queries tried). Its index is older and thinner than
Sogou's; those documents carry metadata.via = "web_search", no account, and a note says why. Neither answering,
Sogou's own refusal is raised.

explicit_only: anti-bot + Chinese-only make it unfit for the blind broad fan-out; the router still
surfaces it as excluded_relevant for thematically matching (Chinese/community) queries, where the
agent names it.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from omniseek.core import diag
from omniseek.core.normalize import Document
from omniseek.core.sources.scrape._base import BaseScrapeAdapter

logger = logging.getLogger(__name__)

_SEARCH = "https://www.sogou.com/iweixin?tab=weixin_vertical&query={query}&s_from=result_up"
_BASE = "https://www.sogou.com/"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_CST = timezone(timedelta(hours=8))  # the dates on the page are China time

# Global in-flight cap on the shared anti-bot host. A search is one request, but nothing bounded the load
# ACROSS concurrent agents (each can name + call this), so an N-agent burst storms the one anti-bot host
# and trips its antispider, emptying the source for the whole burst. This semaphore (held only around the
# egress in _sogou_get) caps concurrent Sogou requests to 2, so a burst paces through. The SogouBlocked
# error stays as the after-block backstop; this stops self-inflicted bursts.
_SOGOU_MAX_INFLIGHT = 2
_sogou_sema = threading.BoundedSemaphore(_SOGOU_MAX_INFLIGHT)


def _sogou_get(sess, url: str, **kwargs):
    """Single Sogou egress chokepoint: every Sogou GET (search, health) passes through here so the global
    in-flight cap (_sogou_sema) bounds concurrent requests to the anti-bot host."""
    with _sogou_sema:
        return sess.get(url, **kwargs)

try:
    from bs4 import BeautifulSoup
    from omniseek.core import curl as _creq  # curl_cffi.requests, every response recorded (upstreams.observe)
    _DEPS_OK = True
except Exception as exc:  # noqa: BLE001 — missing deps must never break server import
    logger.debug("sogou_weixin: bs4/curl_cffi unavailable (%s); adapter inert", exc)
    _DEPS_OK = False


class SogouBlocked(RuntimeError):
    """Sogou served its antispider captcha. Raised, NOT swallowed to [], so the fetcher surfaces a
    BLOCK as an error: a silent 0 here would masquerade as 'no 公众号 articles exist' when the truth is
    'the IP/session is being asked to verify'. A caller seeing this should BACK OFF and retry later."""


class SogouNothing(RuntimeError):
    """Sogou answered its 「抱歉，没有找到相关网页」 block (see the reliance map): it gives that for words with
    thousands of articles, so it is raised and not returned as an empty list."""


class SogouPageChanged(RuntimeError):
    """Sogou answered HTTP 200 with something that is not a result page (an empty body, or no result
    list). Raised for the same reason as SogouBlocked: the endpoint or the markup moved (see the
    reliance map in the module docstring), which is not a query miss."""


_DATE_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_REL_RE = re.compile(r"^(\d+)\s*(分钟|小时|天)前$")


def _parse_date(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """A caption date: YYYY-MM-DD, 「N分钟前 / N小时前 / N天前」, 昨天, 前天; None for anything else."""
    t = (text or "").strip()
    m = _DATE_RE.match(t)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=_CST)
        except ValueError:
            return None
    now = now or datetime.now(_CST)
    m = _REL_RE.match(t)
    if m:
        unit = {"分钟": "minutes", "小时": "hours", "天": "days"}[m.group(2)]
        return now - timedelta(**{unit: int(m.group(1))})
    if t in ("昨天", "前天"):
        return now - timedelta(days=1 if t == "昨天" else 2)
    return None


# The rate-limit placeholder's codes and the sentence the browser shows for each (getRateLimitTitle).
_RATE_LIMIT_RE = re.compile(r"429_(outer|user|inner)\b")
_RATE_LIMIT_TITLES = {"429_outer": "请登录后继续查看内容", "429_user": "请求过于频繁，请过会儿再尝试～",
                      "429_inner": "当前请求量较大，请稍后再试。"}


def _block_reason(final_url: str, html: str) -> Optional[str]:
    """Why Sogou withheld the results, or None: its captcha (a redirect to /captcha/?...antip=..., or
    /antispider/ before), or the WeChat vertical's rate-limit placeholder (see the reliance map)."""
    u = final_url or ""
    if "/captcha" in u or "/antispider" in u or any(
            k in html for k in ("此验证码用于确认", "请输入验证码", "异常访问请求")):
        return "Sogou asked to verify (captcha)"
    m = _RATE_LIMIT_RE.search(html)
    if m or "LoginRequiredPlaceholder" in html or "请登录后继续查看内容" in html:
        code = m.group(0) if m else "429_outer"
        return (f"Sogou rate-limited this exit and withheld the results ({code}, the page says "
                f"「{_RATE_LIMIT_TITLES[code]}」; it wants a captcha or a login)")
    return None


def _page_sketch(html: str) -> str:
    """A few facts about a page that is not a result page, for the error that reports it: its size,
    its <title>, and which known markers it carries, so the next change can be named from the
    diagnostic alone."""
    t = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.DOTALL | re.IGNORECASE)
    marks = [k for k in ("self.__next_f", "pc-search-results", "js-results", "result-card", "VerticalNoResult",
                         "result-status") if k in (html or "")]
    return f"{len(html or '')} chars, title {(t.group(1).strip()[:60] if t else None)!r}, markers {marks}"


def _parse_items(html: str, limit: int) -> list[dict]:
    """Pure HTML → item dicts (NO network), so it can be replayed offline on a saved page. Each item:
    {title, url, snippet, account, date}. A page that says the query found nothing (VerticalNoResult)
    returns []; one with no result list and no such answer raises SogouPageChanged."""
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("article.result-card")
    if not cards and "VerticalNoResult" in html:
        return []
    if not cards and "没有找到相关网页" in html:
        raise SogouNothing("Sogou answered 「抱歉，没有找到相关网页」, which it also gives for words with thousands of "
                           "articles (科技, 强化学习数据): not proof that none exist, try another phrase or later")
    if not cards and not soup.select_one(".js-results"):
        raise SogouPageChanged("Sogou answered a page with no result list (.js-results), no "
                               "article.result-card and no no-result answer: the result page markup "
                               f"changed ({_page_sketch(html)})")
    out: list[dict] = []
    for card in cards:
        a = card.select_one('a[data-log*=\'"linkid":"title"\']')
        if not a or not a.get_text(strip=True) or not a.get("href"):
            continue
        url = urljoin(_BASE, a["href"])
        if url.startswith("http://mp.weixin.qq.com/"):
            url = "https://" + url[len("http://"):]
        snip = card.select_one('a[data-log*=\'"linkid":"summary"\'] p')
        caps = [s.get_text(strip=True) for s in card.select("span.text-yb-caption")]
        date = next((d for d in (_parse_date(c) for c in caps) if d), None)
        account = next((c for c in caps if c and _parse_date(c) is None), None)
        out.append({
            "title": a.get_text(strip=True),
            "url": url,
            "snippet": snip.get_text(" ", strip=True) if snip else "",
            "account": account,
            "date": date,
        })
        if len(out) >= limit:
            break
    return out


def _article_url(url: str) -> Optional[str]:
    """An article's own address without the search engine's leftovers (empty ``amp=`` parameters), or None
    for a page that is not a 公众号 article."""
    u = urlsplit(url or "")
    if (u.hostname or "").lower() != "mp.weixin.qq.com":
        return None
    if u.path.startswith("/s/"):
        return f"https://mp.weixin.qq.com{u.path}"
    q = parse_qs(u.query)
    keep = [(k, q[k][0]) for k in ("__biz", "mid", "idx", "sn", "chksm") if q.get(k)]
    return "https://mp.weixin.qq.com/s?" + urlencode(keep, safe="=") if len(keep) >= 4 else None


class SogouWeixinAdapter(BaseScrapeAdapter):
    name = "sogou_weixin"
    description = (
        "微信公众号文章关键词搜索 (Sogou Weixin): the only free keyword index over WeChat "
        "公众号 articles, which Google does NOT crawl. Reach for Chinese first-hand / "
        "specialist 公众号 writing (industry/行业号, 学院官方号, niche expertise, 经验贴) on a "
        "topic. Returns title + snippet + 公众号 name + date + an mp.weixin.qq.com link "
        "(metadata.permanent_url false = a Sogou-signed temporary link). When Sogou withholds the "
        "results, a web search of mp.weixin.qq.com answers instead (metadata.via = web_search: older, "
        "thinner, no 公众号 name)."
    )
    explicit_only = ("searches WeChat public accounts through Sogou, which turns quick callers away: name it when "
                     "you want what Chinese public accounts wrote on a topic")
    kind = "lookup"
    domains = ["community", "news", "media"]
    regions = ["cn"]
    modes = ["UNWALL"]
    cache_ttl = 3600
    rank = False  # Sogou returns server-side relevance order; keep it

    @staticmethod
    def _session():
        s = _creq.Session(impersonate="chrome")
        s.headers.update({"user-agent": _UA, "accept-language": "zh-CN,zh;q=0.9"})
        return s

    @staticmethod
    def _check(r) -> str:
        """The page text of a search response, or raise: SogouBlocked for the captcha, SogouPageChanged
        for a 200 that is not a result page. A non-200 returns '' (a transient failure)."""
        text = r.text or ""
        why = _block_reason(str(getattr(r, "url", "") or ""), text)
        if why:
            raise SogouBlocked(f"{why}: back off and retry later")
        if r.status_code != 200:
            logger.warning("sogou_weixin: HTTP %s", r.status_code)
            return ""
        if not text.strip():
            raise SogouPageChanged(
                f"Sogou answered HTTP 200 with an empty body ({r.headers.get('content-type')}): not a result "
                "page, the search endpoint moved or stopped answering this client")
        return text

    def _raw_fetch(self, query: str, limit: int):
        if not _DEPS_OK:
            return None
        try:
            r = _sogou_get(self._session(), _SEARCH.format(query=quote(query)), timeout=20)
            text = self._check(r)
            return _parse_items(text, limit) if text else None
        except (SogouBlocked, SogouNothing, SogouPageChanged) as exc:
            # a block or a moved page is not a miss: another index answers, else it surfaces as an error
            return self._web_index(query, limit, exc)
        except Exception as exc:  # noqa: BLE001 — genuine transient failure → None → [] (contract)
            logger.warning("sogou_weixin fetch failed: %s", exc)
            return None

    @staticmethod
    def _web_index(query: str, limit: int, exc: Exception) -> list[dict]:
        """The web-search backend's articles for the query (see FALLBACK above), else ``exc`` is raised."""
        from omniseek.core.sources.api import _search_backend as backend
        try:
            with diag.second_try():
                hits = backend.search_web(f"site:mp.weixin.qq.com {query}", max(limit, 8))
        except Exception as why:  # noqa: BLE001 -- the backend's own failure is not this source's answer
            logger.warning("sogou_weixin: web-search fallback failed too: %s", why)
            raise exc from None
        out = []
        for h in hits:
            url = _article_url(h.get("url") or "")
            if url and h.get("title"):
                out.append({"title": h["title"], "url": url, "snippet": h.get("snippet") or "", "account": None,
                            "date": backend.page_date(h.get("page_age")), "via": "web_search"})
        if not out:
            raise exc
        diag.note("sogou_weixin.backend", body=f"{exc}; these come from a web search of mp.weixin.qq.com instead")
        return out[:limit]

    def _to_documents(self, raw, query, limit) -> list[Document]:
        docs: list[Document] = []
        for it in raw:
            if not it.get("title") or not it.get("url"):
                continue
            docs.append(Document(
                source="sogou_weixin",
                source_id=it["url"],
                url=it["url"],
                title=it["title"],
                content=it.get("snippet") or it["title"],
                author=it.get("account"),
                date=it.get("date"),
                metadata={
                    "account": it.get("account"),
                    "permanent_url": "__biz=" in it["url"] or "/s/" in it["url"],
                    **({"via": it["via"]} if it.get("via") else {}),
                },
            ))
        return docs

    def health_check(self) -> tuple[bool, str]:
        """Light liveness: one search request. Distinguishes answered (a result page) from
        blocked / moved / error."""
        if not _DEPS_OK:
            return False, "bs4/curl_cffi not installed"
        try:
            r = _sogou_get(self._session(), _SEARCH.format(query=quote("人工智能")), timeout=15)  # not 科技: SogouNothing
            text = self._check(r)
            if not text:
                return False, f"HTTP {r.status_code}"
            return True, f"OK ({len(_parse_items(text, 10))} results)"
        except SogouBlocked as exc:
            return False, f"anti-bot: {str(exc)[:120]}"
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {str(exc)[:60]}"

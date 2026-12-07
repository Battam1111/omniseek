"""小木虫 (muchong.com): the forum search over plain HTTP, the thread page through the CDP Chrome.

The search page is server-rendered again: measured 2026-12-02, ``/bbs/search.php?wd=<GBK>`` answers 40 KB with
25 result rows in 0.3 to 0.5 s (in June it answered a "正在加载中" skeleton and the rows came by JS, so this source
rode the shared CDP Chrome and stayed out of the broad sweep until then). The query stays GBK-encoded (legacy
Discuz; UTF-8 is misread as GBK -> off-topic recent posts). A row is a ``th.t_new``: the thread link, an excerpt
of the first post, then the board, the author and the time (China time) in its ``tr``. A page of no results
carries no such row. robots.txt (2026-12-02) does not disallow /bbs/search.php.

A thread page answers a login wall to a guest, so ``afetch_url`` (muchong.com / emuch.net) drives the CDP Chrome,
whose profile may be logged in.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import quote, urljoin, urlparse

import anyio
from bs4 import BeautifulSoup

from omniseek.core import diag, http, portal
from omniseek.core.normalize import Document, jsonsafe
from omniseek.core.sources.scrape._base import BaseScrapeAdapter
from omniseek.core.sources.walled._cdp import cdp_call, content_with_media, images_from_page

logger = logging.getLogger(__name__)

BASE = "https://muchong.com"
SEARCH_URL_TEMPLATE = f"{BASE}/bbs/search.php?wd={{q}}"
_CN = timezone(timedelta(hours=8))
_LOGIN_WALL_MARKERS = (
    "实名认证",
    "根据相关法律法规和政策，该内容需要登录查看",
    "VIP通行码",
)


def _gbk_url_encode(s: str) -> str:
    try:
        return quote(s.encode("gbk"))
    except UnicodeEncodeError:
        return quote(s)


def _is_login_wall(html: str) -> bool:
    """Recognize the measured Muchong thread login wall, not ordinary thread prose."""
    text = BeautifulSoup(html or "", "lxml").get_text(" ", strip=True)
    return all(marker in text for marker in _LOGIN_WALL_MARKERS)


class XiaomuchongAdapter(BaseScrapeAdapter):
    name = "xiaomuchong"
    needs_credentials = False
    kind = "lookup"
    fetch_url_class = "fulltext"
    fetch_url_hosts = ("muchong.com", "emuch.net")
    description = ("小木虫: China's oldest PhD/master's academic forum (since 2001, 5M users): 考博、博后、招生、"
                   "海外博后与访学、基金与论文投稿的讨论与招聘帖. 回帖子标题 + 首帖摘要 + 版块 + 作者 + 时间")
    cache_ttl = 1800

    async def _araw_fetch(self, query: str, limit: int) -> Optional[str]:
        return await http.aget_text(SEARCH_URL_TEMPLATE.format(q=_gbk_url_encode(query)), timeout=20)

    def _to_documents(self, raw: Any, query: str, limit: int) -> list[Document]:
        soup = BeautifulSoup(raw or "", "lxml")
        docs: list[Document] = []
        seen: set[str] = set()
        for th in soup.select("th.t_new"):
            a = th.select_one('a[href*="/t-"]')
            m = re.search(r"/t-(\d+)", a["href"]) if a else None
            title = a.get_text(strip=True) if a else ""
            if not m or not title or m.group(1) in seen:
                continue
            tid = m.group(1)
            seen.add(tid)
            row = th.find_parent("tr")
            excerpt = th.find("div")
            board = row.select_one("td.sort a") if row else None
            author = row.select_one(".emuch_author a") if row else None
            when = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d", row.get_text(" ", strip=True)) if row else None
            board_name = board.get_text(strip=True) if board else ""
            url = urljoin(BASE, a["href"])
            text = excerpt.get_text(" ", strip=True) if excerpt else ""
            docs.append(Document(
                source="xiaomuchong",
                source_id=tid,
                url=url,
                title=title,
                content=text,
                author=author.get_text(strip=True) if author else None,
                date=datetime.strptime(when.group(0), "%Y-%m-%d %H:%M").replace(tzinfo=_CN) if when else None,
                tags=[board_name] if board_name else [],
                metadata={"discuz_thread_id": tid, "board": board_name or None,
                          "raw": jsonsafe({"thread_id": tid, "title": title, "url": url, "excerpt": text})},
            ))
            if len(docs) >= limit:
                break
        return docs

    # ----- bespoke overrides (no base default expresses these) -----------------
    async def afetch_url(self, url: str) -> Optional[Document]:
        host = urlparse(url).hostname or ""
        if "muchong.com" not in host and "emuch.net" not in host:
            return None
        # the CDP page load blocks: a worker thread of the IO lane
        return await anyio.to_thread.run_sync(self._read_thread, url, limiter=portal.IO_LANE)

    def _read_thread(self, url: str) -> Optional[Document]:
        def _navigate(page):
            page.wait_for_selector("h1, #thread_subject, .ts h1", timeout=15000)
            return page.content(), images_from_page(page)

        try:
            html, images = cdp_call(_navigate, initial_url=url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("小木虫 fetch_url failed: %s", exc)
            diag.note("xiaomuchong.fetch_url", url=url, exc=exc)
            return None

        if _is_login_wall(html):
            diag.note(
                "xiaomuchong.login_wall",
                url=url,
                body="Muchong thread returned the login wall; full content needs a logged-in CDP session",
            )
            return None

        soup = BeautifulSoup(html, "lxml")
        title_el = soup.select_one("#thread_subject, .ts h1, h1")
        title_text = title_el.get_text(strip=True) if title_el else "(untitled)"

        body_el = soup.select_one("td.t_f, .t_fsz, div.t_f, .t_msgfont")
        body_text = body_el.get_text("\n", strip=True) if body_el else ""

        m = re.search(r"thread-(\d+)|tid=(\d+)", url)
        tid = (m.group(1) or m.group(2)) if m else url

        return Document(
            source="xiaomuchong",
            source_id=tid,
            url=url,
            title=title_text,
            content=content_with_media(body_text, images),
            media=images,
            metadata={"raw": jsonsafe({"thread_id": tid, "title": title_text,
                                       "url": url, "body": body_text})},
        )

    async def ahealth_check(self) -> tuple[bool, str]:
        raw = await self._araw_fetch("博士", 25)
        if not raw:
            return False, "search page not fetched"
        n = len(self._to_documents(raw, "博士", 25))
        return (True, f"OK (search page, {n} rows)") if n else (False, "search page carried no result row")

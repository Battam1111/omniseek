"""Shared web-search backend for search-index sources (Blind/Glassdoor/X/脉脉/LinkedIn-A).

Reaches walled venues WITHOUT scraping them: queries a SEARCH ENGINE with a
``site:``-scoped query and returns the engine's indexed title+url+snippet. ToS-clean
— reads the engine, never hits the walled site with our UA, so it sidesteps every
robots.txt block on the target.

Three halves, tried in this order:
  * relay: a self-hosted relay (upstreams.json "relay_web_search"), whose model runs the
    native web search. Used when the relay watcher's device key
    (where.relay_device_key) and the relay's address (SERVICES.tsv 服务/search-relay) are both
    readable; ``site:`` / ``-site:`` become the tool's allowed / blocked domains. Up to 8 at once,
    no pacing; 3 failures in a row cool it for 120 s. Any failure falls through to the next half.
  * Brave Search API (robust) when ``<credentials>/brave.json`` has ``api_key``;
  * else DuckDuckGo HTML (keyless, fragile — soft-rate-limits with HTTP 202, so we
    pace, retry, then break the circuit). Drop a Brave key any time to upgrade with
    zero code change.
  * The fallback's declaration (upstreams.json "duckduckgo_html") can switch it off with a
    "disabled" entry (the generic switch: reason + source live there, this module only
    reads it). It is in service: the host it posts to, html.duckduckgo.com, allows / in its
    robots.txt (checked 2026-09-29, see that entry's notes).

All halves are circuit-broken over ONE module-global ledger (Brave and DDG paced too); ``backend_state()`` is the pure read of it, and when no half can
serve, ``search_web`` raises instead of sending (a request into a cooling backend buys
no information and only re-arms the limiter). With the fallback disabled that error is
``WebSearchUnavailable``: the callers answer it with an EMPTY result whose diagnostic is
the error's message (the relay's and Brave's state + the declared reason), and nothing reaches DuckDuckGo.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import anyio
import httpx
from bs4 import BeautifulSoup

from omniseek.core import _guard, _probe, diag, http, portal, upstreams
from omniseek import where

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0 Safari/537.36"
_BRAVE_CRED = where.credentials() / "brave.json"

# Brave resilience: a circuit-breaker + a ~1-req/s rate gate (free tier ≈ 1 qps). Without
# these, a dead/over-quota key is re-hit every call (wasted round-trip that can keep a
# rate-limited key pinned at 429), and a concurrent fan-out trips 429 instantly. State is
# module-global, guarded by _brave_lock.
_brave_lock = threading.Lock()
_brave_cooldown_until = 0.0   # skip Brave entirely until this wall-clock time
_brave_last_call = 0.0        # last Brave request time (min-interval pacing)
# seconds between Brave calls: declared in upstreams.json "brave_search" gate.min_interval_s (1.1 s,
# stricter than both published plans: legacy free 1 query/s, plans since 2026-02-12 50/s). This
# module's own pacer enforces it (gate.http_gate false: no second limiter for the same upstream).
_BRAVE_MIN_INTERVAL = float(upstreams.gate_value("brave_search", "min_interval_s"))

# DDG resilience, the SYMMETRIC half (2026-09-10). DDG was the last-resort backend with NO gate and
# NO breaker: five search-index venues named in one gather pushed Brave into cooldown, all five fell
# onto DDG at once, DDG soft-limited (HTTP 202), and every later call re-hit a limiter it had no way
# to know about — ten sources reading as dead with zero information for the caller. Same shape as
# Brave now: a min-interval gate + an exponential circuit-breaker, one ledger
# under _ddg_lock. 2.5s because DDG's HTML endpoint limits harder than Brave's paid 1 qps.
_ddg_lock = threading.Lock()
_ddg_last_call = 0.0          # last DDG request time (min-interval pacing)
_DDG_MIN_INTERVAL = float(upstreams.gate_value("duckduckgo_html", "min_interval_s"))  # 2.5 s, declared
_ddg_cooldown_until = 0.0     # skip DDG entirely until this wall-clock time
_ddg_consecutive_trips = 0    # consecutive breaker trips; a 200 clears it
_DDG_COOLDOWN_BASE = 90.0     # first trip cools 90s, then 180s, 360s ... (2 ** trips)
_DDG_COOLDOWN_MAX = 600.0     # ceiling: a longer blackout helps nobody
_DDG_TRANSIENT_RETRIES = 2    # bounded retries for a transient network fault (3 tries total)
_DDG_TRANSIENT_BACKOFF = 1.5  # seconds between those retries
_DDG_SOFT_LIMIT_TRIES = 3     # consecutive HTTP 202s that trip the breaker

# The last backend failure, one line, for backend_state() to hand the caller. A cooling backend is
# only actionable if the caller can see WHY it is cooling.
_last_error: Optional[str] = None
# The half that served the last call that returned (relay / brave / ddg), for the health ping's message.
_last_served: Optional[str] = None

# ── the relay half ────────────────────────────────────────────────────────────────────────────────
# A self-hosted relay; its model runs the route's native web search (upstreams.json
# "relay_web_search"). Concurrency is declared there (gate.max_inflight 8, enforced by the semaphore
# below, gate.http_gate false); no minimum interval: the request carries the batch lane, so the relay
# itself lets interactive traffic go first. Its own breaker: _RELAY_BREAK_AFTER failures in a row cool
# it _RELAY_COOLDOWN seconds, then the next call tries it again.
_RELAY_UID = "relay_web_search"
_RELAY_MODEL = "claude-haiku-5.5"
_RELAY_ROW = "服务/search-relay"     # SERVICES.tsv row whose 怎么看活着 cell names the relay's /healthz
_RELAY_HEALTHZ_RE = re.compile(r"https://[^\s'\"]+/healthz")
_RELAY_MAX_INFLIGHT = int(upstreams.gate_value(_RELAY_UID, "max_inflight"))  # 8, declared
_RELAY_MAX_TOKENS = 8192
_RELAY_MAX_USES = 2
_RELAY_TIMEOUT = 60.0             # one search plus a quoted sentence per result; measured 11 to 23 s with 8 at once
_RELAY_RETRY_STATUS = (429, 503, 529)
_RELAY_RETRY_DEFAULT_S = 5.0      # wait before the one resend when the answer carries no Retry-After
_RELAY_RETRY_MAX_S = 20.0         # a longer Retry-After is not waited for: the call falls to Brave / DDG
_RELAY_BREAK_AFTER = 3
_RELAY_COOLDOWN = 120.0
_RELAY_SNIPPET_MAX = 900          # a result may be quoted several times, about 150 characters each
_RELAY_BASE_RETRY_S = 300.0       # an unreadable relay address is looked up again after this long
# Search-tool error codes that are about this query, not the relay: they fall through but do not count
# toward the breaker (one malformed query must not cool the relay for every venue).
_RELAY_QUERY_ERRORS = ("invalid_input", "query_too_long")
# Sites the search tool turns down with a 400 (its crawler is not let in there): 1 of the 14 asked on
# 2026-12-01. A query for one goes to Brave / DDG at once.
_RELAY_REFUSED_SITES = ("reddit.com",)
_RELAY_PROMPT = (
    "只搜这一次，搜索词照给的原文，不改写、不翻译、不加词。\n"
    "搜索词：{terms}\n\n"
    # The citations are what is kept (cited_text, the page's own words); the sentences are not. Measured
    # 2026-12-01 on one query: 10 of 10 results quoted this way, 0 of 10 when asked for a line per result.
    "搜完以后，按搜索结果的顺序逐条各写一句这一页说了什么，每一句都引用那一页的原文；没有内容可引的跳过。"
)
_SITE_RE = re.compile(r"(?<!\S)(-?)site:(\S+)", re.IGNORECASE)

_relay_lock = threading.Lock()
_relay_cooldown_until = 0.0       # skip the relay entirely until this wall-clock time
_relay_consecutive_failures = 0   # failures in a row; a served call clears it
_relay_base_cache: dict = {"t": 0.0, "url": None, "sig": None}
_relay_sem: Optional[asyncio.Semaphore] = None
_relay_sem_loop = None


class _RelayFailed(Exception):
    """The relay half could not answer this call; ``counts`` says whether it counts toward its breaker."""

    def __init__(self, msg: str, counts: bool = True) -> None:
        super().__init__(msg)
        self.counts = counts


def _services_reader():
    """The resident-task table reader, scripts/services.py (the same import omniseek.core.sensor uses)."""
    scripts_dir = Path(__file__).resolve().parents[5] / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    import services  # noqa: PLC0415 -- late: OmniSeek must import without it
    return services


def _read_relay_base() -> Optional[str]:
    """The relay's root URL from SERVICES.tsv (服务/search-relay, 怎么看活着: its /healthz without
    /healthz, as relay_watch.base_url reads it), or None when this deployment has no table or no such row."""
    if where.services_table() is None:
        return None
    try:
        services = _services_reader()
        rows = services.load_table()
        st = services.ST
    except Exception as exc:  # noqa: BLE001 (no readable table = the relay half is not configured)
        logger.warning("relay web search: resident-task table unreadable (%s); relay half off", exc)
        return None
    for row in rows:
        if row.get(st.NAME) == _RELAY_ROW:
            # Held on purpose (有意停用): the relay is stopped, so the relay half is off. From 2026-12-15
            # 11:53 (relay paused) every try waited about 30 s at relay's door for a 502 before the
            # breaker cooled it, and tried again after each cooldown.
            try:
                if st.held(row):
                    return None
            except ValueError as exc:  # TableError: a malformed cell, read as held rather than guessed
                logger.warning("relay web search: %s; relay half off", exc)
                return None
            m = _RELAY_HEALTHZ_RE.search(row.get(st.ALIVE) or "")
            return m.group(0)[:-len("/healthz")] if m else None
    return None


def _relay_table_sig() -> Optional[tuple]:
    """(path, mtime_ns, size, inode) of the table _read_relay_base reads, or None when there is none to stat."""
    if where.services_table() is None:
        return None
    try:
        p = _services_reader().services_tsv_path()
        st = p.stat()
    except Exception:  # noqa: BLE001 (no table: _read_relay_base says why)
        return None
    return (str(p), st.st_mtime_ns, st.st_size, st.st_ino)


def _relay_base() -> Optional[str]:
    """The relay's root URL, read again whenever SERVICES.tsv changes (its mtime, size or inode), so a moved relay
    is followed without restarting OmniSeek; while unreadable, looked up again every _RELAY_BASE_RETRY_S."""
    c = _relay_base_cache
    sig = _relay_table_sig()
    if c["t"] and c["sig"] == sig and (c["url"] or time.time() - c["t"] < _RELAY_BASE_RETRY_S):
        return c["url"]
    c["url"], c["t"], c["sig"] = _read_relay_base(), time.time(), sig
    return c["url"]


def _relay_key() -> Optional[str]:
    """The relay watcher's device key (read only; never printed, logged or put in a diagnostic), or None."""
    try:
        path = where.relay_device_key()
        if path is None:
            return None
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 (absent, unreadable, not registered: the relay half is not configured)
        return None
    k = d.get("key") if isinstance(d, dict) else None
    return k if isinstance(k, str) and len(k) >= 32 else None


def _relay_expected() -> bool:
    """Whether this deployment has a place for the relay key at all (False in the public build)."""
    try:
        return where.relay_device_key() is not None
    except Exception:  # noqa: BLE001 (a table without the name: no place)
        return False


def _relay_creds() -> Optional[tuple[str, str]]:
    """(root URL, key) when the relay half is configured, else None (treated like an unkeyed Brave)."""
    key = _relay_key()
    if not key:
        return None
    base = _relay_base()
    return (base, key) if base else None


def split_sites(query: str) -> tuple[str, list[str], list[str]]:
    """Pure: ``site:a`` / ``-site:b`` operators out of a query -> (the rest, allowed, blocked). The search
    tool takes one list or the other, never both, so blocked is dropped when allowed is given."""
    allowed: list[str] = []
    blocked: list[str] = []

    def take(m: "re.Match") -> str:
        dom = re.sub(r"^https?://", "", m.group(2).strip("\"'"), flags=re.IGNORECASE).rstrip("/")
        target = blocked if m.group(1) else allowed
        if dom and dom not in target:
            target.append(dom)
        return " "

    rest = " ".join(_SITE_RE.sub(take, query or "").split())
    return rest, allowed, ([] if allowed else blocked)


def _url_key(url: str) -> str:
    """A URL as the join key between the tool's results and the answer's citations: no scheme, no www., no
    fragment, no trailing slash, host lower-cased."""
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return (url or "").strip()
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/")
    return f"{host}{path}" + (f"?{p.query}" if p.query else "")


def relay_parse(data: dict, n: int) -> tuple[list[dict], Optional[str], bool]:
    """Pure parse of a relay /v1/messages answer -> (hits, the search tool's error code or None, searched).

    title, url and page_age come from the tool's results; the snippet is the page's own words, the
    cited_text of the citations the answer carries for that URL (several are joined, the ** marks of the
    quoted page dropped), and stays empty when the answer cites nothing from it. What the model wrote
    itself is not kept."""
    hits: list[dict] = []
    seen: set = set()
    quotes: dict[str, list[str]] = {}
    error: Optional[str] = None
    searched = False
    for block in data.get("content") or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "web_search_tool_result":
            searched = True
            c = block.get("content")
            if isinstance(c, dict):
                error = str(c.get("error_code") or "error")
                continue
            for r in c or []:
                if not isinstance(r, dict) or r.get("type") != "web_search_result":
                    continue
                url = r.get("url") or ""
                k = _url_key(url)
                if not url or k in seen:
                    continue
                seen.add(k)
                hits.append({"title": r.get("title") or "", "url": url, "snippet": "",
                             "page_age": r.get("page_age") or None})
        elif kind == "text":
            for c in block.get("citations") or []:
                if not isinstance(c, dict):
                    continue
                said = str(c.get("cited_text") or "").replace("**", "").strip()
                kept = quotes.setdefault(_url_key(str(c.get("url") or "")), [])
                if said and said not in kept:
                    kept.append(said)
    for h in hits:
        h["snippet"] = " … ".join(quotes.get(_url_key(h["url"]), []))[:_RELAY_SNIPPET_MAX]
    return hits[:n], error, searched


def page_date(page_age) -> Optional[datetime]:
    """A hit's ``page_age`` as an aware UTC datetime for Document.date, or None when it cannot be read.
    Read by normalize.to_utc, the one place a time is parsed (ISO forms, "April 30, 2025" as that day
    00:00 UTC, "N minutes/hours/days/weeks ago")."""
    if not isinstance(page_age, str) or not page_age.strip():
        return None
    from omniseek.core.normalize import to_utc
    return to_utc(page_age)


def _relay_slots() -> asyncio.Semaphore:
    """The relay's in-flight limit on the running loop (one semaphore per loop: a semaphore is loop-bound)."""
    global _relay_sem, _relay_sem_loop
    loop = asyncio.get_running_loop()
    if _relay_sem is None or _relay_sem_loop is not loop:
        _relay_sem, _relay_sem_loop = asyncio.Semaphore(_RELAY_MAX_INFLIGHT), loop
    return _relay_sem


def _relay_ok() -> None:
    global _relay_consecutive_failures
    with _relay_lock:
        _relay_consecutive_failures = 0


def _relay_failed(exc: BaseException) -> str:
    """Count a relay failure (when it counts), open the breaker on the _RELAY_BREAK_AFTER-th in a row,
    record it for backend_state, and return the one-line reason."""
    global _relay_cooldown_until, _relay_consecutive_failures
    msg = str(exc) if isinstance(exc, _RelayFailed) else f"{type(exc).__name__}: {exc}"
    tripped = False
    with _relay_lock:
        if getattr(exc, "counts", True):
            _relay_consecutive_failures += 1
            if _relay_consecutive_failures >= _RELAY_BREAK_AFTER:
                _relay_cooldown_until = time.time() + _RELAY_COOLDOWN
                _relay_consecutive_failures = 0
                tripped = True
        until = _relay_cooldown_until
    if tripped:
        msg += f"; {_RELAY_BREAK_AFTER} in a row, cooling {_RELAY_COOLDOWN:.0f}s until {_clock(until)}"
    _fail(f"relay: {msg}")
    return msg


def _relay_part(keyed: bool, relay_error: Optional[str]) -> str:
    """The relay half's state for a no-backend error: unkeyed / failed on this call / cooling."""
    if not keyed:
        return "relay unkeyed"
    if relay_error:
        return f"relay failed ({relay_error[:200]})"
    left = _relay_cooldown_until - time.time()
    return (f"relay until {_clock(_relay_cooldown_until)} ({math.ceil(left)}s)" if left > 0
            else "relay unavailable")


class _BraveUnavailable(Exception):
    """Brave key broken (401/403), its monthly credit used up (402) or rate-limited (429): back off (then
    the fallback, if its declaration allows one)."""

    def __init__(self, msg: str, cooldown: float) -> None:
        super().__init__(msg)
        self.cooldown = cooldown


class WebSearchUnavailable(RuntimeError):
    """No half may serve this call and the fallback is disabled by its declaration: Brave is unkeyed,
    cooling or just failed, and nothing was sent to the fallback. The search-index venues and
    nowcoder's site search answer it with an EMPTY result whose diagnostic is this message, never
    with a silent empty."""


# The upstream the keyless fallback belongs to (upstreams.json). A "disabled" entry there switches the
# fallback off (upstreams.disabled_reason); the declaration holds the reason, this module only reads it.
_FALLBACK_UID = "duckduckgo_html"


def _ddg_off() -> Optional[str]:
    """The declared reason the fallback is out of service, or None when it serves (the usual case)."""
    return upstreams.disabled_reason(_FALLBACK_UID)


def _ddg_refused(off: str) -> "WebSearchUnavailable":
    """The error ``_ddg`` / ``_addg`` raise when the fallback is disabled: whoever the caller is,
    nothing is sent."""
    global _last_error
    _last_error = f"{off} (upstreams.json {_FALLBACK_UID}.disabled); nothing sent to DuckDuckGo"
    return WebSearchUnavailable(_last_error)


def _brave_key():
    try:
        return (json.loads(_BRAVE_CRED.read_bytes()) or {}).get("api_key") or None
    except Exception:  # noqa: BLE001
        return None


def _clock(ts: float) -> str:
    """Wall-clock HH:MM:SS for a cooldown deadline — the form a waiting caller can act on."""
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _fail(msg: str) -> RuntimeError:
    """Record a backend failure for ``backend_state`` and return the error for the caller to raise."""
    global _last_error
    _last_error = msg
    return RuntimeError(msg)


def _ddg_guard() -> None:
    """Refuse to spend a request while DDG is cooling. The breaker only works if a retry inside the
    window sends NOTHING: hitting a soft-limited endpoint again just re-arms its limiter, which is
    exactly how one fan-out kept ten venues dead."""
    remaining = _ddg_cooldown_until - time.time()
    if remaining > 0:
        raise _fail(f"ddg soft rate-limit; cooling {math.ceil(remaining)}s until "
                    f"{_clock(_ddg_cooldown_until)}; no request sent")


def _ddg_trip() -> RuntimeError:
    """Open the DDG breaker after its soft limit exhausted this call's retries: back off
    exponentially (capped), count the trip, and return the error to raise."""
    global _ddg_cooldown_until, _ddg_consecutive_trips
    with _ddg_lock:
        now = time.time()
        if _ddg_cooldown_until > now:  # opened by a call that ran beside this one: the same trip, not another
            cooldown = _ddg_cooldown_until - now
        else:
            cooldown = min(_DDG_COOLDOWN_BASE * 2 ** _ddg_consecutive_trips, _DDG_COOLDOWN_MAX)
            _ddg_consecutive_trips += 1
            _ddg_cooldown_until = now + cooldown
        until = _ddg_cooldown_until
    logger.warning("ddg soft rate-limited → cooling %.0fs (trip %d)", cooldown, _ddg_consecutive_trips)
    return _fail(f"ddg soft rate-limit; cooling {cooldown:.0f}s until {_clock(until)}")


def _ddg_ok() -> None:
    """A 200 clears the trip count — the backoff escalates on CONSECUTIVE failures only."""
    global _ddg_consecutive_trips
    with _ddg_lock:
        _ddg_consecutive_trips = 0


def _ddg_parse(html: str, n: int) -> list[dict]:
    """Pure parse of a DDG HTML result page → [{title, url, snippet}] (no IO, no state)."""
    soup = BeautifulSoup(html, "lxml")
    out: list[dict] = []
    for res in soup.select(".result, .web-result"):
        a = res.select_one(".result__a")
        sn = res.select_one(".result__snippet")
        href = a.get("href") if a else None
        if a and href:
            out.append({"title": a.get_text(strip=True), "url": href,
                        "snippet": sn.get_text(strip=True) if sn else ""})
        if len(out) >= n:
            break
    return out


def _both_cooling(key: Optional[str], relay: str = "relay unkeyed", brave_error: Optional[str] = None,
                  sent: str = "no request sent") -> RuntimeError:
    """The error: name each half's deadline and say plainly what was sent, so the caller
    waits the stated seconds instead of retrying into closed circuits."""
    now = time.time()
    if not key:
        brave_part = "brave unkeyed"
    elif brave_error:
        left = _brave_cooldown_until - now
        brave_part = f"brave failed ({brave_error[:200]})" + (
            f", until {_clock(_brave_cooldown_until)} ({math.ceil(left)}s)" if left > 0 else "")
    else:
        brave_part = (f"brave until {_clock(_brave_cooldown_until)} "
                      f"({math.ceil(max(0.0, _brave_cooldown_until - now))}s)")
    return _fail(f"web-search backend cooling: {relay}, {brave_part}, ddg until {_clock(_ddg_cooldown_until)} "
                 f"({math.ceil(max(0.0, _ddg_cooldown_until - now))}s); {sent}")


def _no_backend(key: Optional[str], ddg_off: Optional[str],
                brave_error: Optional[str] = None, relay: str = "relay unkeyed",
                relay_sent: bool = False) -> RuntimeError:
    """The error for a call no half may serve. With the fallback in service it is the all-halves-
    cooling error above; with the fallback disabled by its declaration it is ``WebSearchUnavailable``,
    naming the relay's and Brave's state (unkeyed / cooling / this call's failure) and the declared reason."""
    global _last_error
    if not ddg_off:
        sent = ("nothing sent to DuckDuckGo" if (brave_error or relay_sent) else "no request sent")
        return _both_cooling(key, relay, brave_error, sent)
    left = _brave_cooldown_until - time.time()
    cooling = (f"cooling {math.ceil(left)}s until {_clock(_brave_cooldown_until)}"
               if key and left > 0 else "")
    if not key:
        brave = "brave unkeyed"
    elif brave_error:
        brave = f"brave failed ({brave_error[:200]})" + (f", {cooling}" if cooling else "")
    else:
        brave = f"brave {cooling or 'unavailable'}"
    sent = "nothing sent to DuckDuckGo" if (brave_error or relay_sent) else "no request sent"
    # the declared reason first: a diagnostic capture keeps only the head of a long message
    _last_error = (f"web-search backend unavailable: {ddg_off} "
                   f"(upstreams.json {_FALLBACK_UID}.disabled); {relay}; {brave}; {sent}")
    return WebSearchUnavailable(_last_error)


def search_web(query: str, n: int = 8) -> list[dict]:
    """Sync entry for a caller on a thread: ``asearch_web`` on the event loop (portal.call)."""
    return portal.call(asearch_web, query, n)


# --- the web search (one implementation; search_web above is its sync entry) ----------------------
# The Brave 1qps rate gate (_brave_last_call + _brave_lock) reserves the slot under the lock (brief, no
# IO) then `await anyio.sleep` OFF the lock (a sleep holding _brave_lock on the loop would freeze every
# coroutine); the network on a shared AsyncHopClient (the redirect rule on every hop; the relay, Brave and
# DuckDuckGo upstreams themselves are limited by this module, gate.http_gate false, and it backs off on
# Retry-After itself, upstreams.SELF_BACKOFF, so its responses are recorded with the deferral off); the
# DDG 202 backoff via anyio.sleep. The BeautifulSoup parse is pure CPU, on the loop.
_aclient: Optional[httpx.AsyncClient] = None
_aclient_init_lock = threading.Lock()


def _aget_client() -> httpx.AsyncClient:
    global _aclient
    if _aclient is None:
        with _aclient_init_lock:
            if _aclient is None:
                try:
                    import h2  # noqa: F401
                    _h2 = True
                except Exception:  # noqa: BLE001
                    _h2 = False
                _aclient = http.AsyncHopClient(timeout=15, http2=_h2, follow_redirects=True,
                                               defer_on_429=False,   # upstreams.SELF_BACKOFF
                                               limits=httpx.Limits(max_keepalive_connections=8,
                                                                   max_connections=16,
                                                                   keepalive_expiry=30.0))
    return _aclient


async def _abrave(query: str, n: int, key: str) -> list[dict]:
    global _brave_last_call
    # Rate gate: RESERVE the next Brave slot under the lock (brief, no IO), then wait for it OFF the lock
    # via anyio.sleep -- holding _brave_lock across an await would block the loop. Every Brave call stays
    # >= _BRAVE_MIN_INTERVAL apart (free tier ~1 qps), so a concurrent venue fan-out can't trip 429.
    with _brave_lock:
        now = time.time()
        wait = _BRAVE_MIN_INTERVAL - (now - _brave_last_call)
        if wait < 0:
            wait = 0.0
        _brave_last_call = now + wait  # reserve the slot at the reserved start time
    if wait > 0:
        await anyio.sleep(wait)
    r = await _aget_client().get(
        "https://api.search.brave.com/res/v1/web/search",
        params={"q": query, "count": min(n, 20)},
        headers={"X-Subscription-Token": key, "Accept": "application/json"},
        timeout=15,
    )
    upstreams.observe_response("brave_search", r, defer_on_429=False)  # upstreams.SELF_BACKOFF
    if r.status_code in (401, 403):
        raise _BraveUnavailable(f"brave key rejected ({r.status_code})", 3600)
    if r.status_code == 402:  # opens again with the next billing month; asking sooner only gets another 402
        raise _BraveUnavailable("brave's monthly credit is used up (402)", 3600)
    if r.status_code == 429:
        ra = upstreams.parse_retry_after(r.headers)
        raise _BraveUnavailable("brave rate-limited (429)", 60 if ra is None else ra)
    r.raise_for_status()
    web = (r.json().get("web") or {}).get("results") or []
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")} for x in web[:n]]


def _relay_error_code(resp: httpx.Response) -> str:
    """The relay's error code ({"type":"error","error":{"message":<code>}}), only the characters a code
    has (the same reading as relay_watch.error_code); never the body text."""
    try:
        m = (resp.json().get("error") or {}).get("message")
    except Exception:  # noqa: BLE001
        return ""
    return re.sub(r"[^a-z0-9_.]", "", str(m or "").lower())[:80]


async def _arelay(query: str, n: int, base: str, key: str) -> list[dict]:
    """One search through the relay: the query's ``site:`` / ``-site:`` become allowed / blocked domains,
    the rest is the search term, sent as given. A 429 / 503 / 529 is sent once more after its Retry-After
    (5 s when none, not waited for past _RELAY_RETRY_MAX_S). Raises _RelayFailed on any other outcome
    than a search that ran."""
    terms, allowed, blocked = split_sites(query)
    tool: dict = {"type": "web_search_20250305", "name": "web_search", "max_uses": _RELAY_MAX_USES}
    if allowed:
        tool["allowed_domains"] = allowed
    elif blocked:
        tool["blocked_domains"] = blocked
    body = {"model": _RELAY_MODEL, "max_tokens": _RELAY_MAX_TOKENS, "stream": False,
            "messages": [{"role": "user", "content": _RELAY_PROMPT.format(terms=terms or query)}],
            "tools": [tool]}
    headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
               "anthropic-version": "2023-06-01", "x-relay-lane": "batch"}
    async with _relay_slots():
        for attempt in range(2):
            r = await _aget_client().post(base + "/v1/messages", json=body, headers=headers,
                                          timeout=_RELAY_TIMEOUT)
            upstreams.observe_response(_RELAY_UID, r, defer_on_429=False)  # upstreams.SELF_BACKOFF
            if r.status_code in _RELAY_RETRY_STATUS and attempt == 0:
                ra = upstreams.parse_retry_after(r.headers)
                wait = _RELAY_RETRY_DEFAULT_S if ra is None else float(ra)
                if wait <= _RELAY_RETRY_MAX_S:
                    await anyio.sleep(wait)
                    continue
            break
    if r.status_code != 200:
        code = _relay_error_code(r)
        # a 400 / 404 / 410 / 422 is an answer about this request, not the relay's health (_guard's rule)
        raise _RelayFailed(f"HTTP {r.status_code}" + (f" {code}" if code else ""),
                           counts=_guard.counts_against_upstream(status=r.status_code))
    try:
        data = r.json()
    except ValueError as exc:
        raise _RelayFailed("answer is not JSON") from exc
    if not isinstance(data, dict):
        raise _RelayFailed("answer is not a JSON object")
    hits, error, searched = relay_parse(data, n)
    if error and not hits:
        raise _RelayFailed(f"search tool error {error}", counts=error not in _RELAY_QUERY_ERRORS)
    if not searched:
        raise _RelayFailed(f"the model did not search (stop_reason {data.get('stop_reason')!s:.40})")
    return hits


async def _addg_gate() -> None:
    """Rate gate: serialize DDG calls ≥ _DDG_MIN_INTERVAL apart, so a concurrent venue fan-out can't
    soft-limit it. RESERVE the next slot under the lock (brief, no IO), then wait for it OFF the lock
    via anyio.sleep: holding _ddg_lock across an await would block the loop."""
    global _ddg_last_call
    with _ddg_lock:
        now = time.time()
        wait = _DDG_MIN_INTERVAL - (now - _ddg_last_call)
        if wait < 0:
            wait = 0.0
        _ddg_last_call = now + wait  # reserve the slot at the reserved start time
    if wait > 0:
        await anyio.sleep(wait)


async def _addg(query: str, n: int) -> list[dict]:
    off = _ddg_off()
    if off:  # disabled by its declaration: refuse here too, whoever called
        raise _ddg_refused(off)
    _ddg_guard()  # cooling → raise WITHOUT sending anything
    soft = 0       # consecutive HTTP 202 soft rate-limits this call
    transient = 0  # transient network faults this call
    while True:
        await _addg_gate()
        _ddg_guard()  # again: a call beside this one may have opened the breaker while this one waited
        try:
            r = await _aget_client().post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
                headers={"User-Agent": UA},
                timeout=15,
            )
        except httpx.TransportError as exc:
            # A transport fault (connect / read / remote-protocol / an SSL EOF) is usually the link
            # blinking, not the engine refusing. Retrying it a bounded number of times is the
            # difference between a blip and a declared TOTAL failure of web search.
            if transient < _DDG_TRANSIENT_RETRIES:
                transient += 1
                logger.warning("ddg transport error (%s) — retry %d/%d", exc, transient,
                               _DDG_TRANSIENT_RETRIES)
                await anyio.sleep(_DDG_TRANSIENT_BACKOFF)
                continue
            raise _fail(f"DDG request failed: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            logger.warning("ddg request failed: %s", exc)
            # DDG is the LAST-RESORT backend (search_web falls back to it when Brave is unkeyed),
            # so its failure is a TOTAL failure of web search. Returning [] published that as
            # "the web has no such page", which is the one thing a retrieval layer must never say.
            raise _fail(f"DDG request failed: {exc}") from exc
        if r.status_code == 200:
            _ddg_ok()
            return _ddg_parse(r.text, n)  # pure CPU, on the loop
        if r.status_code == 202:  # DDG soft rate-limit — pace and retry, then break the circuit
            soft += 1
            if soft >= _DDG_SOFT_LIMIT_TRIES:
                raise _ddg_trip()
            await anyio.sleep(2.0 + (soft - 1) * 2.0)
            continue
        raise _fail(f"DDG request failed: HTTP {r.status_code}")


async def asearch_web(query: str, n: int = 8) -> list[dict]:
    """``site:``-scoped web search → ``[{title, url, snippet, page_age}]`` (page_age only from the relay;
    None from the others). The relay if configured, else (or when it fails) Brave if keyed, else the DDG
    fallback unless its declaration disables it.

    All halves are circuit-broken, so the FIRST thing this does is read the breakers: when none can
    serve it raises WITHOUT sending anything (a request into a cooling backend buys no information and
    re-arms the limiter). ``backend_state()`` is the pure read of the same ledger. With the fallback
    disabled, "none can serve" means the relay and Brave are unkeyed, cooling or failing, and the error
    is ``WebSearchUnavailable`` carrying the declared reason.

    (CN-engine backends rejected 2026-06-03: cn.bing.com IGNORES the ``site:`` operator
    → returns general web junk; Baidu blocks the bot; Sogou's xhs index is sparse. Brave
    honors ``site:``; the relay's search takes the site as an allowed domain.)"""
    global _brave_cooldown_until, _last_served
    _guard.refuse_cache_only()   # before the ledger: a refusal further in would read as a backend's failure
    relay = _relay_creds()
    relay_error = None
    refused = any(d.split("/")[0].lower().removeprefix("www.") in _RELAY_REFUSED_SITES
                  for d in split_sites(query)[1])
    if relay and not refused and time.time() >= _relay_cooldown_until:
        try:
            hits = await _arelay(query, n, *relay)
        except Exception as exc:  # noqa: BLE001 (any relay failure falls through to Brave / DDG)
            relay_error = _relay_failed(exc)
            logger.warning("relay web search failed (%s) → brave/ddg", relay_error)
        else:
            _relay_ok()
            _last_served = "relay"
            return hits
    relay_part = _relay_part(bool(relay), relay_error)
    key = _brave_key()
    now = time.time()
    brave_ok = bool(key) and now >= _brave_cooldown_until
    ddg_off = _ddg_off()
    ddg_ok = not ddg_off and now >= _ddg_cooldown_until
    if not brave_ok and not ddg_ok:
        raise _no_backend(key, ddg_off, relay=relay_part, relay_sent=bool(relay_error))
    if brave_ok:
        brave_error = None
        try:
            hits = await _abrave(query, n, key)
            _last_served = "brave"
            return hits
        except _BraveUnavailable as exc:
            _brave_cooldown_until = time.time() + exc.cooldown  # circuit-breaker: stop hitting it
            _fail(f"brave: {exc}")
            brave_error = str(exc)
            logger.warning("brave unavailable (%s) → %s for %.0fs", exc,
                           "no fallback" if ddg_off else "DDG", exc.cooldown)
        except Exception as exc:  # noqa: BLE001
            _fail(f"brave: {type(exc).__name__}: {exc}")
            brave_error = f"{type(exc).__name__}: {exc}"
            logger.warning("brave search failed, %s: %s",
                           "no fallback" if ddg_off else "falling back to ddg", exc)
        if not ddg_ok:  # Brave just fell over and the fallback is cooling or disabled
            raise _no_backend(key, ddg_off, brave_error, relay=relay_part, relay_sent=bool(relay_error))
    hits = await _addg(query, n)
    _last_served = "ddg"
    return hits


def _cooling_until_iso(until: float) -> Optional[str]:
    """ISO-8601 local deadline for a breaker, or None when that half is not cooling."""
    if until <= time.time():
        return None
    try:
        return datetime.fromtimestamp(until).astimezone().isoformat(timespec="seconds")
    except Exception:  # noqa: BLE001 (a formatting failure must never break a state read)
        return None


def backend_state() -> dict:
    """PURE READ of the shared backend's ledger — sends NOTHING, judges nothing.

    The caller's missing half: when ten venues come back empty at once, "the backend is cooling for
    another 84s" and "these venues have no such page" are opposite conclusions, and only this
    tells them apart. omniseek_search stamps this into ``_meta.web_search_backend`` when it is not nominal.

    ``active`` is the half a call would try first RIGHT NOW, in the order relay, brave, ddg ("none" =
    all closed, so a call sends nothing); ``cooling_s`` is the remaining seconds rounded UP, 0 when
    that half is open. ``relay.keyed`` / ``brave.keyed`` say whether that half is configured.
    ``ddg.disabled`` is the declared reason the fallback is out of service (None when it serves);
    a disabled fallback is never ``active`` and its cooldown does not decide ``nominal``. In a
    deployment that has a place for the relay key, an unkeyed relay is not nominal either: the caller
    then reads that the calls fall to Brave / DDG and their batch rule applies."""
    now = time.time()
    relay_left = max(0.0, _relay_cooldown_until - now)
    brave_left = max(0.0, _brave_cooldown_until - now)
    ddg_left = max(0.0, _ddg_cooldown_until - now)
    relay_keyed = _relay_creds() is not None
    keyed = bool(_brave_key())
    ddg_off = _ddg_off()
    if relay_keyed and relay_left <= 0:
        active = "relay"
    elif keyed and brave_left <= 0:
        active = "brave"
    elif not ddg_off and ddg_left <= 0:
        active = "ddg"
    else:
        active = "none"
    return {
        "nominal": (active != "none" and relay_left <= 0 and brave_left <= 0
                    and (bool(ddg_off) or ddg_left <= 0)
                    and (relay_keyed or not _relay_expected())),
        "active": active,
        "relay": {"keyed": relay_keyed, "cooling_s": math.ceil(relay_left),
                  "cooling_until": _cooling_until_iso(_relay_cooldown_until)},
        "brave": {"keyed": keyed, "cooling_s": math.ceil(brave_left),
                  "cooling_until": _cooling_until_iso(_brave_cooldown_until)},
        "ddg": {"cooling_s": math.ceil(ddg_left),
                "cooling_until": _cooling_until_iso(_ddg_cooldown_until),
                "consecutive_trips": _ddg_consecutive_trips,
                "min_interval_s": _DDG_MIN_INTERVAL,
                "disabled": ddg_off},
        "last_error": _last_error,
    }


_ping = {"t": 0.0, "ok": None, "msg": "", "noted": []}


async def abackend_ping() -> tuple[Optional[bool], str]:
    """Cached (10 min) backend reachability — so N venues' health checks cost ~1 real hit
    (avoids a rate-limit storm when the watchdog probes every search-index venue). A cold or expired
    cache under concurrent probes makes ONE real hit: the callers await one shared task
    (``asyncio.shield``: one caller giving up never cancels the probe the others wait on).
    A failed ping's records (the backend address and method, from the egress layer) are relayed to
    every caller's health tap, not only to the one whose context ran it, so each venue that fails on
    it names the address for the exit-node sweep."""
    now = time.time()
    if _ping["msg"] and now - _ping["t"] < 600:
        ok, msg = _ping["ok"], _ping["msg"]
    else:
        loop = asyncio.get_running_loop()
        task = _ping.get("task")
        if task is None or task.done() or task.get_loop() is not loop:
            task = _ping["task"] = loop.create_task(_aping())
        ok, msg = await asyncio.shield(task)
    if ok is False:
        diag.relay(_ping.get("noted"))
    return ok, msg


async def _aping() -> tuple[Optional[bool], str]:
    """The probe behind ``abackend_ping``."""
    now = time.time()
    state = backend_state()
    if state["active"] == "none":
        ddg_off = state["ddg"].get("disabled")
        if ddg_off and not state["brave"]["keyed"] and not state["relay"]["keyed"]:
            # Not a cooldown: no engine this eye may use until the relay or Brave is keyed (or the
            # declaration enables a fallback). Down, and cached like any real probe result.
            ok, msg = False, (f"no web-search backend: relay unkeyed, brave unkeyed; {ddg_off} "
                              f"(upstreams.json {_FALLBACK_UID}.disabled)")
            _ping.update(t=now, ok=ok, msg=msg, noted=[])
            return ok, msg
        # A probe must not spend the very thing it is checking: every half is closed, so send
        # NOTHING. None (not verified), deliberately: a cooldown is a transient state that
        # self-heals, a False here would let the watchdog mark all ten venues down and HIDE them
        # for a blip, and a True would claim a check nobody ran. None moves no
        # counter and reads as `unverified`. Deliberately NOT cached either, so the next probe
        # after the cooldown sees the truth.
        ddg_part = (f"ddg disabled: {ddg_off}" if ddg_off
                    else f"ddg {state['ddg']['cooling_s']}s")
        return None, _probe.breaker_open(f"web-search backend cooling: relay "
                                         f"{state['relay']['cooling_s']}s / brave "
                                         f"{state['brave']['cooling_s']}s / {ddg_part}; will self-heal")
    backend = state["active"]
    with _probe.watching() as led, diag.tap() as noted:
        try:
            await asearch_web("site:example.com test", n=1)  # reachable if no exception (empty is fine)
            ok, msg = True, f"OK ({_last_served or backend} backend)"
        except Exception as exc:  # noqa: BLE001
            ok, msg = False, f"{backend}: {type(exc).__name__}: {exc}"
            if _probe.says_rate_limited(str(exc)):
                # The engine's own rate-limit signal (DuckDuckGo's 202 soft limit, Brave's 429):
                # it answered, but not whether search serves: not verified. Cached like any probe
                # result, so ten venues asking at once cannot re-probe a rate-limited engine.
                ok, msg = None, f"not verified: rate-limited ({msg})"
    ok, msg = _probe.reread(ok, msg, led)
    msg = f"{msg} [active: {backend_state()['active']}]"
    _ping.update(t=now, ok=ok, msg=msg, noted=list(noted) if ok is False else [])
    return ok, msg

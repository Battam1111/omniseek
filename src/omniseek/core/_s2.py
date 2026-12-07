"""Shared Semantic Scholar plumbing: one client, one breaker, one id-normalizer.

Semantic Scholar backs the cartographer (field_skeleton source="s2" + recommend)
and the relationship layer (resolve_identity, coauthors, the paper-anchored
disambiguator). Before this module, FIVE call sites each constructed their own
``SemanticScholar(api_key=...)`` client from ``auth.load`` and TWO of them carried
their own copy of the bare-arXiv-id / DOI → S2-prefix normalizer; nothing shared
the polite-pool rate limit or protected OmniSeek from S2's frequent 429 storms.
This is the symmetric twin of ``_openalex`` for the S2 backend:

  get_client()              one shared keyed client (singleton, lazy, thread-safe)
  norm_s2_id()              the bare arXiv id / DOI → "ArXiv:" / "DOI:" prefix, the
                            ONE place that truth lives (a bare id is SILENTLY rejected
                            by S2's paper/recommend endpoints — returns nothing)
  BoundedSemaphore          global politeness cap (S2 free tier = 5000 req/5min shared;
                            with the key 1 RPS guaranteed) so a parallel fan-out can't
                            429-storm itself and trip the breaker — same idea as _openalex
  circuit breaker (S2Down)  consecutive failures open the circuit briefly so a dead /
                            rate-limited S2 fails FAST instead of stacking the lib's
                            tenacity backoff across callers (mirror of OpenAlexDown)
  retry=False + _aretry_rl  the lib's OWN tenacity retry (default retry=True does
                            stop_after_attempt(10) + wait_exponential(5,60) ~= 250s of hidden
                            backoff on a 429) is turned OFF at construction so it can no longer
                            pre-empt the breaker with a ~260s fake-hang (the field_skeleton cold-
                            seed symptom); a SHORT eye-owned bounded retry (a few seconds) rides a
                            brief throttle, then degrades fast and lets the breaker take over
  thin async wrappers       aget_paper / aget_paper_references / aget_paper_citations /
                            asearch_paper / aget_recommended_papers / asearch_author /
                            aget_author_papers (the library's async client, awaited on the
                            loop; snippet search is asnippet_search)
                            — each with the semaphore + breaker, the
                            bounded-iteration page cap (the "limit == page size, iterating
                            a PaginatedResults pages through EVERY page" trap the
                            cartographer comment warns about), and exception → degrade.

Judgment-free plumbing only; callers keep their own caching + doc assembly + the
agent-facing shaping. No ranking, no relevance, no doc building here.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from typing import Iterable, Optional

import anyio
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt

from omniseek.core import _guard as _guard_mod
from omniseek.core import _probe, diag, paging, portal, upstreams

logger = logging.getLogger(__name__)

TIMEOUT = 15  # per-call ceiling. S2 single-call responses are normally <5s; a call past 15s is a
              # throttle/stall, so 15s (was 25) fails it sooner — tightens the overhang past an
              # assemble's overall deadline and lets the breaker trip faster. Safe for the single-call
              # callers (relations, recommend) and moot for the broad-search source (11s deadline drops
              # it first). The aggregate hang fix is the cartographer assemble deadline, not this.

_BREAK_AFTER = 5      # consecutive failures that open the circuit
_BREAK_FOR_S = 120.0  # seconds the circuit stays open

# Global politeness cap: at most _MAX_CONCURRENCY in-flight S2 calls across ALL callers
# (cartographer's per-seed reference/citation fan-out + relations' parallel per-author
# work fetch). S2's keyless pool is a SHARED 5000 req/5min bucket and aggressively 429s;
# even with the API key the guarantee is ~1 RPS. Bounding concurrent in-flight keeps a
# parallel fan-out from tripping a 429 storm → which would open the shared breaker and
# degrade every S2-backed capability at once. Lower than _openalex's 8 because S2 throttles
# far harder than OpenAlex's polite pool.
# (the value, 4, is declared in upstreams.json "s2" gate.max_inflight; bound below from the guard)

# Rate cap: space S2 request STARTS at least _MIN_INTERVAL_S apart so a fan-out across the S2-backed
# capabilities (the field_skeleton/recommend cartographer burst + the relations per-author fetch + the
# semantic_scholar source) can never spike the per-second rate and 429 the whole shared key. The
# semaphore bounds CONCURRENCY; this bounds RATE; together a burst is impossible by construction (the
# root cause of the 429 storms that trip the shared breaker and degrade every S2 capability at once).
# 1.0s honors S2's ~1 RPS keyed guarantee exactly (the docstring's "even with the key 1 RPS"); S2
# throttles far harder than OpenAlex's polite pool, hence the much wider interval than _openalex's 0.2.
# (the value, 1.0 s, is declared in upstreams.json "s2" gate.min_interval_s; bound below)
# How long ONE caller may wait on the gate: until its own deadline, the
# permit wait and the start wait together. A 429 storm (each failed call retries, and every attempt
# reserves another 1s-apart slot) grows the backlog, and a caller with no deadline once sat 886s on the
# gate (field_skeleton, which now carries its own deadline); a start past the caller's deadline is not
# reserved (raise S2Down → the wrapper degrades to []/None), so the backlog drains rather than growing.

# The shared load-guard (concurrency cap + rate pacer + circuit breaker): the registry's ONE S2
# BackendGuard, built from the declared gate (upstreams.json "s2": 4 in flight, starts >= 1.0 s apart
# for the published keyed 1 RPS), so s2_authors' keyless calls through the shared http client queue on
# the same object. The breaker state dict + its lock, the semaphore and the pace lock/state live on the
# guard; the module reaches them by name below so every threshold, sleep, log message and error path is
# unchanged.
_guard = upstreams.guard("s2", log=logger)
_MAX_CONCURRENCY = _guard.max_inflight
_MIN_INTERVAL_S = _guard.min_interval_s
_state = _guard.state   # health / recently_throttled read fails / open_until / last_429
_lock = _guard.lock
_sema = _guard.sema
_pace_state = _guard.pace_state   # the guard's start-slot state (an alias)
_pace_lock = _guard.pace_lock


def _refuse(waited: float) -> S2Down:
    """The error for a request the gate could not start before the caller's deadline (used by the
    permit-first hold): S2Down, and nothing is reserved, so the backlog drains."""
    return S2Down(_guard_mod.deadline_refusal("s2 gate", waited))


# Eye-owned bounded retry on a 429, REPLACING the lib's (now-disabled) 10x/250s tenacity backoff.
# A 429 surfaces from the lib as ConnectionRefusedError (see _is_rate_limit); with the lib's own retry
# off, this SHORT loop rides out a brief throttle (the common case: clears in seconds) while a sustained
# throttle fails fast (a few seconds, not 260s) and lets the breaker take over. Bound, not abandon: it
# only shortens the doomed churn, never the still-productive retrying.
_RL_RETRIES = 2              # retries AFTER the first attempt (3 attempts total)
_RL_BACKOFF_S = (1.5, 3.0)   # waits between attempts (rate-limit only); added budget <= ~4.5s


class S2Down(RuntimeError):
    """Raised immediately while the circuit is open (recent consecutive failures), and when the pool
    or the rate backlog sheds the call: nothing was sent."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        _probe.note_held(str(self))   # a running health check records that nothing was sent


def breaker_open() -> bool:
    """True iff the shared S2 circuit is currently open (recent consecutive failures). A non-probing
    read of the breaker state, mirror of _openalex.breaker_open, so callers can stamp a degraded
    flag without an upstream probe."""
    with _lock:
        return time.time() < _state["open_until"]


def recently_throttled(within_s: float = 120.0) -> bool:
    """True iff S2 rate-limited us (HTTP 429) within ``within_s`` seconds, OR the circuit is open.
    Lets a caller tell a THROTTLE-induced empty result (retry / switch backend) apart from a genuine
    no-match. The 429 is stamped by _record_fail on a SINGLE failure, so this catches a cold-call
    throttle that has not yet tripped the (5-consecutive) breaker."""
    with _lock:
        last = _state.get("last_429", 0.0)
        open_until = _state.get("open_until", 0.0)
    return time.time() < open_until or (last > 0 and time.time() - last < within_s)


# ── shared client (singleton, lazy, thread-safe) ─────────────────────────────
# One ``SemanticScholar`` client reused across the cartographer + relations call sites
# instead of five fresh constructions. The semanticscholar lib's client is a thin httpx
# wrapper and is safe to share for concurrent reads; the global _sema still bounds in-flight
# concurrency. Keyed from auth.load("semantic_scholar") (OmniSeek's API key → un-throttled
# tier), falling back to the S2_API_KEY env var, then the keyless shared pool.
_client = None  # type: ignore[var-annotated]
_client_lock = threading.Lock()


def _load_api_key() -> Optional[str]:
    from omniseek.core import auth  # local import: keep module import cheap + acyclic
    import os

    creds = auth.load("semantic_scholar") or {}
    key = creds.get("api_key") or os.environ.get("S2_API_KEY")
    return key or None


def get_client():
    """The shared, lazily-built Semantic Scholar client (singleton)."""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                from semanticscholar import SemanticScholar  # local: lib is a soft dep
                # retry=False turns OFF the lib's own tenacity backoff. Its default (retry=True) does
                # stop_after_attempt(10) + wait_exponential(5,60) ~= 250s of HIDDEN backoff on a 429,
                # which pre-empts this module's breaker/pace and surfaces as a ~260s fake-hang (the
                # field_skeleton cold-seed symptom). With it off, a 429 surfaces here in ~1s and the
                # eye owns the short, bounded retry (_aretry_rl) instead.
                _client = SemanticScholar(api_key=_load_api_key(), timeout=TIMEOUT, retry=False)
                _bound_requests(_client)
    return _client


def _bound_requests(client) -> None:
    """A total deadline on every request the library sends (design decision of 2026-09-29 on section
    17.5, item 2). semanticscholar reads each response inside its own httpx.AsyncClient, where the
    eye cannot see the body arrive to renew the gate's lease; so each request is cut at TIMEOUT from
    its start instead (asyncio.wait_for cancels it), which is never past the permit's lease (it ends
    TIMEOUT after the waiting budget, and the request starts within that budget). One call can send
    several requests under one hold (a paginated call reads its pages there: an author's 200 works
    come 100 to a page); a request starts only after the one before it returned, which is the call's
    progress, so it first renews the holds it runs under to TIMEOUT from now (asyncio.run gives the
    library's coroutine a copy of the caller's context, where the holds are registered). The
    requester is the library's own object (semanticscholar 0.12:
    ``_AsyncSemanticScholar._requester``); a library that keeps it elsewhere is left as it is, and a
    stuck call is then reclaimed by the lease."""
    try:
        requester = client._AsyncSemanticScholar._requester
        inner = requester.get_data_async
    except AttributeError:
        logger.warning("s2: the library's requester is not where expected; no total deadline")
        return

    async def get_data_async(*args, **kwargs):
        _guard_mod.renew_handles(_guard_mod.active_handles())   # the lease now ends where this is cut
        return await asyncio.wait_for(inner(*args, **kwargs), TIMEOUT)
    requester.get_data_async = get_data_async


# ── id normalization (single source of truth) ────────────────────────────────
_ARXIV_RE = re.compile(r"\d{4}\.\d{4,5}(v\d+)?")


def norm_s2_id(s: str) -> str:
    """Normalize a seed id to a form Semantic Scholar accepts.

    A BARE arXiv id ("2203.02155") or a DOI is SILENTLY rejected by the S2
    paper/recommend endpoints (returns nothing, no error) — they need the
    "ArXiv:" / "DOI:" prefix. S2 paperIds and CorpusIDs already pass through.
    This is the ONE place this truth lives (was duplicated in cartographer +
    relations); it makes the docstrings' "pass arXiv ids / DOIs" actually true.
    """
    s = (s or "").strip()
    if _ARXIV_RE.fullmatch(s):
        return "ArXiv:" + s
    if s.lower().startswith("10.") or "doi.org/" in s.lower():
        return "DOI:" + s.split("doi.org/")[-1].strip("/")
    return s


# ── breaker bookkeeping ──────────────────────────────────────────────────────
def _check_open() -> None:
    with _lock:
        if time.time() < _state["open_until"]:
            raise S2Down(f"circuit open {_state['open_until'] - time.time():.0f}s more")


def _record_ok() -> None:
    _guard.record_ok()


def _is_rate_limit(exc: Exception) -> bool:
    """True when ``exc`` is S2's 429 signature. The semanticscholar lib masks the HTTP
    status behind its tenacity backoff: a 429 surfaces as ConnectionRefusedError or a
    RetryError whose message carries "429" / "Too Many Requests". This is the ONE place
    that detection lives."""
    if isinstance(exc, ConnectionRefusedError):
        return True
    msg = str(exc)
    return "429" in msg or "Too Many Requests" in msg or "ConnectionRefusedError" in msg


_RL_TEXT = ("HTTP 429 from Semantic Scholar (rate limit; the semanticscholar library raises it as "
            "ConnectionRefusedError, no connection was refused)")


def _failure_text(exc: Exception) -> str:
    """What a failure says in the log and the diagnostic: a rate limit is named as one. The library's
    ConnectionRefusedError for a 429 read as "the host refuses connections" to a caller (PQDVRF
    tspcf2, 2026-10-20) while the host answered every time (10-16 to 10-20: 331 of 920 requests were
    429, no connection failed, OmniSeek's host breaker for it never opened)."""
    return _RL_TEXT if _is_rate_limit(exc) else str(exc)


def _note_failed(label: str, exc: Exception) -> None:
    """The failure's diagnostic: a rate limit as the 429 S2 answered, not the library's exception."""
    if _is_rate_limit(exc):
        diag.note(f"s2.{label}", status=429, body=_RL_TEXT)
    else:
        diag.note(f"s2.{label}", exc=exc)


# The semanticscholar library turns an answered 400 / 404 into exceptions of its own that carry no
# status (semanticscholar 0.12 ApiRequester: BadQueryParametersException, ObjectNotFoundException);
# named here so the breaker's one rule (_guard.counts_against_upstream) sees the status S2 answered.
_LIB_ANSWER_STATUS = {"BadQueryParametersException": 400, "ObjectNotFoundException": 404}


def _record_fail(exc: Optional[Exception] = None) -> None:
    throttled = exc is not None and _is_rate_limit(exc)
    if throttled:  # stamp it so ahealth() can surface it honestly
        with _lock:
            _state["last_429"] = time.time()
    # bump the streak unless S2 answered "no such paper" / "bad query"; opens the circuit at
    # _BREAK_AFTER consecutive (logs on open)
    _guard.record_fail(exc, status=_LIB_ANSWER_STATUS.get(type(exc).__name__), throttled=throttled)


def _rl_policy() -> dict:
    return dict(
        stop=stop_after_attempt(_RL_RETRIES + 1),
        wait=lambda state: _RL_BACKOFF_S[min(state.attempt_number - 1, len(_RL_BACKOFF_S) - 1)],
        retry=retry_if_exception(lambda e: isinstance(e, Exception) and _is_rate_limit(e)),
        reraise=True,
    )


async def _aretry_rl(ado):
    """Await ``ado()``, retrying ONLY on a rate-limit (429 -> ConnectionRefusedError; see _is_rate_limit)
    with OmniSeek's own SHORT bounded backoff (``anyio.sleep``). Any other exception propagates on the
    first occurrence. This is the retry budget (the lib's own overspends at ~250s); here it
    is a handful of seconds, after which the caller degrades + the breaker takes over."""
    return await AsyncRetrying(sleep=anyio.sleep, **_rl_policy())(ado)


async def _acall(label: str, afn):
    """Run one S2 call, ``await afn()`` (the library's ASYNC call on the shared client's
    ``_AsyncSemanticScholar``, or a raw request), behind the breaker, the permit + start slot awaited on
    the loop (``_guard.ahold``) and OmniSeek-owned rate-limit retry (``_aretry_rl``). ``S2Down``
    propagates immediately while the circuit is open; a 429 is retried a few times (bounded); any other
    exception trips the breaker and re-raises so the wrapper degrades."""
    _check_open()

    async def _attempt():
        # Permit FIRST, then the 1 s start slot while holding it (the declared keyed 1 RPS): pacing
        # before the permit let slots reserved while all 4 permits were busy fire back to back when
        # slow calls finished. Both waits end at the caller's deadline: S2Down (degrade).
        async with _guard.ahold(_refuse, request_s=TIMEOUT):
            return await afn()

    try:
        r = await _aretry_rl(_attempt)
        _record_ok()
        return r
    except S2Down as exc:
        diag.note(f"s2.{label}", exc=exc)
        raise
    except Exception as exc:
        _record_fail(exc)
        _note_failed(label, exc)
        raise


async def _abounded(label: str, amake_iter, cap: int) -> list:
    """Collect a lazy ``PaginatedResults`` HARD-BOUNDED to ``cap`` items, behind the semaphore +
    breaker, degrading to ``[]`` when the first page fails. ``amake_iter()`` awaits the library's
    ASYNC call (its first page); each later page is ``async_next_page()``. Every page is its own turn
    at the gate (``_guard.ahold``: permit, then the 1 s start slot) and its own rate-limit retry, so
    the pages of one call are paced like separate requests.

    The semanticscholar lib's ``limit`` is the PAGE SIZE, and iterating a PaginatedResults
    auto-fetches EVERY page (a famous seed with thousands of citers once paged without end: 358 s,
    3750 nodes, a 429 storm). So the pages are fetched here one by one, never by iterating: the
    caller asks for a page of ``min(cap, the endpoint's largest page)`` and the next page is fetched
    only while fewer than ``cap`` items are in hand, the lib reports a next page, and the caller's
    deadline leaves room for it (``paging.room_for_another``). A later page that fails ends the
    paging with the items already in hand."""
    try:
        _check_open()

        async def _first():
            async with _guard.ahold(_refuse, request_s=TIMEOUT):
                return await amake_iter()

        t0 = time.monotonic()
        results = await _aretry_rl(_first)
        _record_ok()
    except S2Down as exc:
        logger.warning("s2 %s skipped: %s", label, exc)
        diag.note(f"s2.{label}", exc=exc)
        return []
    except Exception as exc:  # noqa: BLE001 — bounded iteration degrades to empty
        _record_fail(exc)
        logger.warning("s2 %s failed: %s", label, _failure_text(exc))
        _note_failed(label, exc)
        return []
    if cap <= 0:
        return []
    if not hasattr(results, "async_next_page"):
        return list(results or [])[:cap]

    async def _next():
        async with _guard.ahold(_refuse, request_s=TIMEOUT):
            await results.async_next_page()

    # _has_next_page is the lib's own test (semanticscholar 0.x PaginatedResults: the server's
    # `next` offset or a continuation token, under its max_results).
    while len(results.items) < cap and results._has_next_page():
        if not paging.room_for_another(time.monotonic() - t0, _MIN_INTERVAL_S):
            break
        t0 = time.monotonic()
        try:
            _check_open()
            await _aretry_rl(_next)
            _record_ok()
        except S2Down as exc:
            diag.note(f"s2.{label}", exc=exc)
            break
        except Exception as exc:  # noqa: BLE001 — keep the pages already in hand
            _record_fail(exc)
            logger.warning("s2 %s next page failed: %s", label, _failure_text(exc))
            _note_failed(label, exc)
            break
    return list(results.items)[:cap]


# ── thin wrappers (cartographer + relations call these instead of raw client) ─
# Each carries the semaphore + breaker. Single-record calls degrade to None; the
# paginated calls degrade to a bounded list. Callers keep their own cache + assembly.

def failure_reason(exc: Exception) -> str:
    """A short, stable reason code for why one S2 call failed, for callers that must SAY why a
    record is missing instead of dropping it silently: rate_limited (HTTP 429 after the bounded
    retries) / circuit_open (the breaker or the rate backlog refused to send) / not_found (S2 has
    no paper under that id) / error:<type> (anything else)."""
    if isinstance(exc, S2Down):
        return "circuit_open"
    if _is_rate_limit(exc):
        return "rate_limited"
    if type(exc).__name__ == "ObjectNotFoundException" or "not found" in str(exc).lower():
        return "not_found"
    return f"error:{type(exc).__name__}"


async def afetch_paper(paper_id: str, fields: Optional[list[str]] = None):
    """One paper record by id (normalized), as ``(record, None)`` or ``(None, reason)`` where
    reason is a failure_reason() code. Same semaphore + breaker + bounded retry as aget_paper."""
    try:
        kwargs = {"fields": fields} if fields else {}
        rec = await _acall("get_paper", lambda: get_client()._AsyncSemanticScholar.get_paper(
            norm_s2_id(paper_id), **kwargs))
    except Exception as exc:  # noqa: BLE001
        logger.warning("s2 get_paper %s failed: %s", paper_id, exc)
        return None, failure_reason(exc)
    if rec is None:
        return None, "empty_record"
    return rec, None


async def aget_paper(paper_id: str, fields: Optional[list[str]] = None):
    """One paper record by id (normalized). None on any failure / breaker-open."""
    return (await afetch_paper(paper_id, fields))[0]


async def aget_papers(paper_ids: list[str], fields: list[str]) -> Optional[list]:
    """Many paper records in ONE call (/graph/v1/paper/batch, at most 500 ids; an id S2 does not know is left
    out). None when S2 did not answer, [] when it knows none of them."""
    if not paper_ids:
        return []
    try:
        return await _acall("get_papers", lambda: get_client()._AsyncSemanticScholar.get_papers(
            [norm_s2_id(x) for x in paper_ids[:500]], fields=fields))
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in _LIB_ANSWER_STATUS:
            return []
        logger.warning("s2 get_papers (%d) failed: %s", len(paper_ids), _failure_text(exc))
        return None


async def asearch_paper(query: str, limit: int = 10, fields: Optional[list[str]] = None,
                        **kwargs) -> list:
    """Search papers, HARD-BOUNDED to ``limit`` (pages of at most 100: /graph/v1/paper/search takes
    limit <= 100, https://api.semanticscholar.org/api-docs/graph, and the lib refuses more). Extra kwargs (year / venue / min_citation_count) pass through to the lib. Returns a
    list (degrades to [] on error). The library's own async call (the shared client's
    ``_AsyncSemanticScholar``, the object its sync methods drive through asyncio.run, so the total
    deadline of ``_bound_requests`` applies here too), awaited on the caller's loop."""
    page = paging.page_size(limit, 100)
    fkw = {"fields": fields} if fields else {}
    return await _abounded(
        "search_paper",
        lambda: get_client()._AsyncSemanticScholar.search_paper(query or "", limit=page, **fkw, **kwargs),
        limit)


async def asnippet_search(query: str, limit: int = 20) -> list:
    """Passage-level full-text retrieval via S2 ``/graph/v1/snippet/search`` — the exact SENTENCES /
    sections across S2's open-access full-text corpus that match ``query`` (not just papers/abstracts).
    The ``semanticscholar`` lib does NOT expose this endpoint, so it is a raw ``http.aget_json`` wrapped
    in ``_acall`` for the SAME pace/semaphore/breaker guard every S2 caller shares (never hit S2 outside
    ``_acall``; the shared helper's own gate is then a no-op, the task already holds it). Returns the
    raw ``data`` list of ``{score, paper, snippet}`` records; degrades to [] on error (a 429 surfaces
    as aget_json -> None -> [], so the pace+concurrency guard still bounds it even though the breaker
    cannot see the swallowed 429)."""
    async def _go():
        from omniseek.core import http
        _ok, key = await portal.run_io(_load_api_key)  # bounded; past it the call goes without the key
        headers = {"x-api-key": key} if key else {}
        # S2's snippet/search default response already carries paper.{corpusId,title,authors,
        # openAccessInfo} + snippet.{text,snippetKind,section,snippetOffset}; a custom ``fields`` param
        # 400s on this endpoint (its field grammar differs from /paper/search), so we take the default
        # shape. publicationDate / citationCount are simply absent (never fabricated).
        params = {"query": query or "", "limit": max(1, min(int(limit or 20), 1000))}
        # A penalty-boxed S2 host can manifest as connect failures, so an in-slot retry would double one paced request.
        data = await http.aget_json("https://api.semanticscholar.org/graph/v1/snippet/search",
                                    params=params, headers=headers, timeout=TIMEOUT,
                                    retry_transient=False)
        return (data or {}).get("data", []) or []
    try:
        return await _acall("snippet_search", _go) or []
    except Exception:  # noqa: BLE001 — degrade to [] like the other wrappers (breaker already tripped upstream)
        return []


async def aget_paper_references(paper_id: str, limit: int, fields: Optional[list[str]] = None) -> list:
    """A paper's references, HARD-BOUNDED to ``limit`` (pages of at most 1000, the endpoint's limit:
    https://api.semanticscholar.org/api-docs/graph, /paper/{id}/references). Returns the
    edge records (each carries ``.paper`` + ``.intents`` / ``.isInfluential``)."""
    page = paging.page_size(limit, 1000)
    fkw = {"fields": fields} if fields else {}
    return await _abounded("get_paper_references",
                           lambda: get_client()._AsyncSemanticScholar.get_paper_references(norm_s2_id(paper_id), limit=page, **fkw),
                           limit)


async def aget_paper_citations(paper_id: str, limit: int, fields: Optional[list[str]] = None) -> list:
    """A paper's citations, HARD-BOUNDED to ``limit`` (pages of at most 1000, the endpoint's limit:
    https://api.semanticscholar.org/api-docs/graph, /paper/{id}/citations). Returns the
    edge records (each carries ``.paper`` + ``.intents`` / ``.isInfluential``)."""
    page = paging.page_size(limit, 1000)
    fkw = {"fields": fields} if fields else {}
    return await _abounded("get_paper_citations",
                           lambda: get_client()._AsyncSemanticScholar.get_paper_citations(norm_s2_id(paper_id), limit=page, **fkw),
                           limit)


async def aget_recommended_papers(paper_id: str, fields: Optional[list[str]] = None,
                                  limit: int = 20) -> list:
    """Recommended papers for ONE seed. The lib returns a plain list, but we cap
    defensively to ``limit`` regardless. Degrades to [] on error / breaker-open."""
    try:
        kwargs = {"fields": fields} if fields else {}
        raw = await _acall("get_recommended_papers",
                           lambda: get_client()._AsyncSemanticScholar.get_recommended_papers(
                               norm_s2_id(paper_id), limit=min(limit, 100), **kwargs))
    except Exception as exc:  # noqa: BLE001
        logger.warning("s2 get_recommended_papers %s failed: %s", paper_id, exc)
        return []
    return list(raw or [])[:limit]


async def aget_recommended_papers_from_lists(positive_paper_ids: Iterable[str],
                                             fields: Optional[list[str]] = None,
                                             negative_paper_ids: Optional[Iterable[str]] = None,
                                             limit: int = 20) -> list:
    """Recommended papers from MULTIPLE positive seeds (and optional negatives). Seeds are
    normalized. Capped defensively to ``limit`` (mirrors the single-seed sibling). Degrades
    to [] on error / breaker-open."""
    pos = [norm_s2_id(s) for s in (positive_paper_ids or [])]
    neg = [norm_s2_id(s) for s in (negative_paper_ids or [])] if negative_paper_ids else None
    try:
        def _go():
            kwargs = {"positive_paper_ids": pos, "limit": min(limit, 100)}
            if fields:
                kwargs["fields"] = fields
            if neg:
                kwargs["negative_paper_ids"] = neg
            return get_client()._AsyncSemanticScholar.get_recommended_papers_from_lists(**kwargs)
        raw = await _acall("get_recommended_papers_from_lists", _go)
    except Exception as exc:  # noqa: BLE001
        logger.warning("s2 get_recommended_papers_from_lists failed: %s", exc)
        return []
    return list(raw or [])[:limit]


async def asearch_author(name: str, limit: int = 10) -> list:
    """Search authors by name, HARD-BOUNDED to ``limit`` (pages of at most 1000, the endpoint's
    limit: https://api.semanticscholar.org/api-docs/graph, /author/search). Returns a list (degrades to [])."""
    page = paging.page_size(limit, 1000)
    return await _abounded("search_author",
                           lambda: get_client()._AsyncSemanticScholar.search_author(name, limit=page),
                           limit)


async def aget_author_papers(author_id: str, limit: int, fields: Optional[list[str]] = None) -> list:
    """One author's papers, HARD-BOUNDED to ``limit`` (pages of at most 1000, the endpoint's limit:
    https://api.semanticscholar.org/api-docs/graph, /author/{id}/papers). Returns a list (degrades to [])."""
    page = paging.page_size(limit, 1000)
    fkw = {"fields": fields} if fields else {}
    return await _abounded("get_author_papers",
                           lambda: get_client()._AsyncSemanticScholar.get_author_papers(author_id, limit=page, **fkw),
                           limit)


# ── shared health probe (single-flight + 60s cache) ──────────────────────────
_HEALTH_TTL_S = 60.0
_health: dict = {"at": 0.0, "result": None}


async def ahealth(timeout: float = 8.0) -> tuple[Optional[bool], str]:
    """ONE shared upstream probe for every S2-backed capability (single-flight + 60s cache).

    Mirror of ``_openalex.ahealth``: the cartographer (field_skeleton/recommend), the relations
    layer (resolve_identity/coauthors) and the semantic_scholar source all delegate here instead
    of each probing S2 in its own health_check; the all-source health sweep otherwise fired them
    all at once, bursting the shared key into a 429 storm and tripping the breaker, so one transient
    probe storm read as "every S2 source down". One minimal search call (limit=1, fields=title) tests
    connectivity + key validity + the breaker/rate state, cached 60s and single-flighted
    (``_probe.shared_verdict``) so N concurrent callers cause exactly ONE upstream call. A 429 is S2
    rate-limiting us: it answered, but not whether search serves, so the verdict is None (not
    verified); a recent-429 stamp is surfaced in the message of a
    healthy verdict so an active throttle stays legible.

    NOTE: the ``timeout`` arg is accepted for call-site parity with ``_openalex.ahealth``; the shared
    client's timeout is fixed at construction (TIMEOUT), so it is advisory here, not re-applied.
    """
    return await _probe.shared_verdict(_health, _HEALTH_TTL_S, _aprobe)


async def _aprobe() -> tuple[Optional[bool], str]:
    """The probe behind ``ahealth`` (run once per TTL by ``_probe.shared_verdict``)."""
    try:
        # ONE minimal call through _acall (so it shares the pace + semaphore + breaker and an
        # exception surfaces, unlike the degrading wrappers). Awaiting the library's async
        # search_paper reads its first page: the HTTP call happens here.
        await _acall("health", lambda: get_client()._AsyncSemanticScholar.search_paper(
            "machine learning", limit=1, fields=["title"]))
        ok, msg = True, "OK (shared S2 upstream reachable)"
    except S2Down as exc:
        # Self-shed (breaker / pool), NOT upstream-down: a genuine outage raises the raw
        # exception below. Don't flip every S2-backed source down on a transient breaker-open.
        # Nothing was sent, so nothing was verified: None (the watchdog's `unverified`), neither
        # healthy nor failing; it self-heals when the breaker closes.
        with _lock:
            left = _state["open_until"] - time.time()
        ok, msg = None, (_probe.breaker_open("Semantic Scholar, eye backing off", left) if left > 0
                         else f"not verified: OmniSeek shed the probe, nothing sent ({exc})")
    except Exception as exc:  # noqa: BLE001
        # A 429 is S2 rate-limiting us: it answered, but not whether search serves, so it is
        # NOT verified (None), never healthy and never down. Any
        # other exception is a genuine outage.
        if _is_rate_limit(exc):
            ok, msg = None, f"{_probe.rate_limited('api.semanticscholar.org')}: {type(exc).__name__}"
        else:
            ok, msg = False, f"{type(exc).__name__}: {exc}"
    with _lock:
        last = _state.get("last_429", 0.0)
    if ok and last and (time.time() - last) < 1800 and "429" not in msg:
        msg = (f"OK (probe live), but a 429 hit {int(time.time() - last)}s ago: S2 is actively "
               "throttling the shared key; the data path falls back to cache while it backs off")
    return ok, msg

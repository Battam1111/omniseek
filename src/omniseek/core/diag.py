"""Opt-in failure-evidence trace: OmniSeek's "what went wrong" capture for a SINGLE source.

When omniseek_fetch(source, query) comes back empty or errored, the agent that has to FIX
the source (the /eye-fix skill) needs evidence: which egress helper failed, the HTTP
status + a body snippet, the exception type. This module is that capture, and nothing
more. The razor: it stores; it never judges (the fixing agent judges the root cause).

Design (deliberately small):
  - A contextvar holds either None (the default: capture OFF) or a list (capture ON).
  - ``enable()`` turns capture on FOR THE CURRENT THREAD/CONTEXT by setting the var to a
    fresh list; ``drain()`` returns that list and resets to None.
  - The shared egress helpers (http / _openalex / _github / _s2 / _stackexchange / _cdp)
    call ``note(...)`` ONLY on their failure branches. When capture is OFF (the var is
    None) ``note`` is a cheap no-op, so the broad search_many fan-out (which never calls
    ``enable()``) pays ZERO cost and never cross-contaminates one source's trace with
    another's. Capture is armed ONLY around a single fetch_one_with_diag run.
  - ``tap()`` is a second, independent listener for a caller that wants every failure a whole
    piece of work noted, however its inner steps arm and drain their own capture (a source's
    health check arms one around its fetch and keeps it to itself). The source-health job taps
    each probe, so a source that failed leaves the addresses it failed on for the exit-node
    sweep (eye.exit_node). enable/drain behave the same with or without a tap.

fail-open is absolute: every function here swallows its own errors. A bug in the
diagnostic path must NEVER turn a working retrieval into a broken one. note() that raises
internally is caught; a body that will not stringify is dropped; a URL that will not parse
is passed through best-effort. The capture is a luxury; the retrieval is the product.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Iterator, Optional

from omniseek import redact as _redact

# None = capture OFF (the default, and the broad-search state). A list = capture ON; note()
# appends to it. The default is shared, but enable() always sets a FRESH list, so two
# concurrent armed contexts never share a list (contextvars are per-logical-context).
_trace_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_diag", default=None)
# None = no tap. A tuple of lists = the open taps, outermost first: every note() made in this context
# (and the tasks and threads that copy it) is also appended to each of them, whatever _trace_var holds
# at that moment. A tap opened inside another adds its list and keeps the outer ones: an adapter tapping
# its own page reads (llm_leaderboard, github, arxiv...) must not hide them from the health probe's tap,
# or the exit-node sweep sees "no address" for that source (llm_leaderboard, 11-10).
_tap_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_diag_tap", default=None)
# True inside ``second_try``: the source's own way in has failed, and another one is being tried.
_second_try_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_diag_second_try", default=False)

_PACKAGE = __name__.split(".", 1)[0]
_MAX_BODY = 500       # a body snippet beyond this is truncated (a marker is appended)
_MAX_CAPTURES = 50    # an upper bound on captures per run, so a retry storm cannot grow unbounded

# Query-string keys whose VALUE is a credential and must be stripped before a capture is shown
# to the fixing agent (the trace is read by an agent + may be logged). Case-insensitive match.
# ONE list for the whole eye: omniseek.redact owns it (logs, tool results and state files use it too).
_SECRET_KEYS = _redact.SECRET_PARAMS

# Request headers that carry a credential whatever their value looks like: never kept in a record.
_SECRET_HEADERS = frozenset({"cookie", "proxy-authorization", "x-auth-token", "x-csrf-token"})

# The diagnostic's historical marker for a masked value, kept so existing readers see no change.
_DIAG_MASK = "<redacted>"


def enable() -> None:
    """Arm capture for the current context: set the var to a FRESH list. Idempotent-ish (a
    second call just starts a new list, dropping any not-yet-drained captures, which is the
    intended reset). Called by fetch_one_with_diag right before it runs the adapter."""
    try:
        _trace_var.set([])
    except Exception:  # noqa: BLE001 (arming must never raise into the caller)
        pass


def active() -> bool:
    """True iff capture is currently armed (the var holds a list, not None)."""
    try:
        return _trace_var.get() is not None
    except Exception:  # noqa: BLE001
        return False


def strip_secrets(url: Optional[str]) -> Optional[str]:
    """The url exactly as ``note`` records it (credential values masked): what a reader compares a
    record's ``url`` with to find the records about one address."""
    return _strip_secrets(url)


def _strip_secrets(url: Optional[str]) -> Optional[str]:
    """Return ``url`` with any credential-bearing query-string VALUES replaced by ``<redacted>``,
    keeping every other byte of the query VERBATIM. LOSSLESS by design: a parse_qsl +
    urlencode round-trip force-decodes percent-escapes as UTF-8 (errors=replace) and re-encodes
    form-style, so a legacy-GBK query (Discuz srchtxt=%B2%A9%BA%F3) shows as %EF%BF%BD
    garbage with + spaces: the diagnostic then LIED about the URL actually sent and misled a
    2026-07-09 investigation into a nonexistent adapter "encoding bug". A diagnostic must never
    alter the evidence it reports; only the secret VALUES are substituted. The rule is the shared
    one in omniseek.redact (it rewrites nothing but the masked values). Never raises."""
    if not url:
        return url
    return _redact.redact(url, mask=_DIAG_MASK)


def _redact_text(text: Optional[str]) -> Optional[str]:
    """Scrub credential values from FREE TEXT (exc/body): an httpx exception message is literally
    "... for url 'https://api.adzuna.com/...?app_key=SECRET'", so a body/exc field would leak the
    secret the url field already scrubs. Same shared rule as _strip_secrets. Never raises."""
    if not text:
        return text
    return _redact.redact(text, mask=_DIAG_MASK)


def note(helper: str, *, url: Optional[str] = None, status: Optional[int] = None,
         body: Optional[object] = None, exc: Optional[BaseException] = None,
         final: bool = False, headers: Optional[dict] = None, method: Optional[str] = None,
         tap_only: bool = False, retry_after: Optional[str] = None) -> None:
    """Append ONE failure record to the active trace (a no-op when capture is OFF).

    Called ONLY from the failure branches of the shared egress helpers (never the success
    path). ``helper`` names the egress (e.g. "http.get", "openalex.get_json", "cdp_call").
    ``url`` has its credential query values stripped; ``body`` is stringified + truncated to
    ``_MAX_BODY``; ``exc`` is reduced to ``type: message``. Fail-open: any internal error is
    swallowed so a diagnostic bug can never break the retrieval it is observing.

    ``final=True`` is an adapter's settled answer on the URL it owns: the thing is not there (an
    upstream API said 404 / 401 for it). The record carries ``"final": True`` and ``body`` is the
    caller-facing reason; the URL read (fetcher._afetch_url_via_adapters_with_reason) then stops and
    returns that reason, trying no other reader and no generic web read. Only the adapter that
    recognised the URL as its own says this, and only on an answer that names the thing as absent,
    never on a timeout, a rate limit or a gate that sent nothing. A final record is kept past the
    capture cap, so a long run of earlier records cannot drop it.

    ``headers`` are the request headers a refetch of ``url`` must send to get the same answer (levels.fyi
    serves its page only to a request carrying a browser's navigation headers): the record carries them
    as ``headers`` and the exit-node sweep refetches with them instead of OmniSeek's bare User-Agent.
    Credential-bearing names (Authorization, Cookie, an API key...) are never recorded.

    ``method`` is the request's HTTP method; a record carries it as ``method`` only when it is not GET,
    and the exit-node sweep refetches ``url`` with it (a POST-only API answers a GET 404 or 405 on a
    node that reaches it: mycareersfuture, statcan_wds). The request body is never recorded.

    ``tap_only=True`` gives the record to the open taps only, not to the armed trace: the egress layer a
    module drives itself (``http.adirect``, ``http.AsyncHopClient``) records every failed request this
    way, so a failing health probe leaves the address and method for the exit-node sweep, while a named
    drill's diagnostic and an ``omniseek_read`` reason keep coming from the module's own notes.

    ``retry_after`` is the error answer's Retry-After header as the upstream sent it (``retry_after_of``
    reads it off the response headers); the record carries it as ``retry_after``."""
    try:
        trace = None if tap_only else _trace_var.get()
        taps = [t for t in (_tap_var.get() or ()) if final or len(t) < _MAX_CAPTURES]
        if trace is not None and len(trace) >= _MAX_CAPTURES and not final:
            trace = None  # this run already hit the cap
        if trace is None and not taps:
            return  # capture OFF and no tap (the broad-search path), or both full
        rec: dict = {"helper": helper}
        if url is not None:
            rec["url"] = _strip_secrets(str(url))
        if status is not None:
            rec["status"] = status
        if body is not None:
            try:
                text = body if isinstance(body, str) else str(body)
            except Exception:  # noqa: BLE001 (an object whose __str__ raises is just dropped)
                text = None
            if text:
                text = _redact_text(text)
                rec["body"] = text[:_MAX_BODY] + ("…(truncated)" if len(text) > _MAX_BODY else "")
        if exc is not None:
            rec["exc"] = (_redact_text(f"{type(exc).__name__}: {exc}") or "")[:_MAX_BODY]
            if type(exc).__module__.split(".", 1)[0] == _PACKAGE:
                rec["ours"] = True   # an exception of OmniSeek's own: its words are for the reader, not its class
        if method and str(method).upper() != "GET":
            rec["method"] = str(method).upper()
        if retry_after:
            rec["retry_after"] = str(retry_after)[:100]
        if final:
            rec["final"] = True
        if _second_try_var.get():
            rec["second_try"] = True
        if headers:
            kept = {str(k): str(v) for k, v in headers.items()
                    if str(k).lower() not in _SECRET_KEYS and str(k).lower() not in _SECRET_HEADERS}
            if kept:
                rec["headers"] = kept
        if trace is not None:
            trace.append(rec)
        for t in taps:
            t.append(rec)
    except Exception:  # noqa: BLE001 (capture must never raise into a live retrieval)
        pass


@contextmanager
def tap() -> Iterator[list]:
    """Listen to every failure noted inside the block, as a list of the same records ``drain`` returns
    (at most ``_MAX_CAPTURES``). Independent of ``enable``/``drain``: an inner step arming and draining
    its own capture does not take the records away from the tap, and the tap changes nothing they see.
    A tap opened inside the block does not take them away either: each record goes to every open tap.
    The list is shared by the tasks and threads that copy this context (portal.run, anyio threads)."""
    seen: list = []
    token = _tap_var.set((*(_tap_var.get() or ()), seen))
    try:
        yield seen
    finally:
        _tap_var.reset(token)


@contextmanager
def second_try() -> Iterator[None]:
    """Around another way to the same posts, taken because the source's own brought nothing: what fails in
    here is noted as such, and does not become the reason the source gives. Reddit's archive was down, and
    the answer named the used-up quota of the web search that was tried after it."""
    token = _second_try_var.set(True)
    try:
        yield
    finally:
        _second_try_var.reset(token)


def relay(records: Optional[list]) -> None:
    """Hand records a shared probe noted in another context (records ``note`` made, so already redacted
    and bounded) to the taps open here. A probe whose one result many callers share (the web-search
    backend ping, one real request per 10 minutes for every search-index venue) leaves its records with
    the caller whose context ran it; each other caller relays them, so its health probe names the address
    too. Fail-open like ``note``."""
    try:
        for t in _tap_var.get() or ():
            for rec in records or ():
                if isinstance(rec, dict) and len(t) < _MAX_CAPTURES:
                    t.append(dict(rec))
    except Exception:  # noqa: BLE001
        pass


def drain() -> list:
    """Return the captures collected since ``enable()`` and reset capture to OFF.

    Always returns a list (``[]`` when nothing was captured or capture was never armed), and
    leaves the var at None so a reused pool thread starts clean. Never raises."""
    try:
        trace = _trace_var.get()
        _trace_var.set(None)
        return list(trace) if trace else []
    except Exception:  # noqa: BLE001
        return []


def so_far() -> list:
    """What the running source has noted up to now (a copy, capture left on); ``[]`` when capture is off."""
    try:
        return [dict(rec) for rec in _trace_var.get() or ()]
    except Exception:  # noqa: BLE001
        return []


def again(records: Optional[list]) -> None:
    """Put records ``so_far`` returned, kept beside an empty answer (``cache.set``), into the trace of the
    source that was just handed that answer: it is told why it is empty, as the first asker was."""
    try:
        trace = _trace_var.get()
        if trace is not None:
            trace.extend(dict(rec) for rec in (records or ())[:max(0, _MAX_CAPTURES - len(trace))]
                         if isinstance(rec, dict))
    except Exception:  # noqa: BLE001
        pass


def retry_after_of(headers: object) -> Optional[str]:
    """The Retry-After header of a response, verbatim (seconds or an HTTP date), or None. Never raises."""
    try:
        v = headers.get("Retry-After") if headers is not None else None  # type: ignore[attr-defined]
        if v is None:
            return None
        return str(v).strip() or None
    except Exception:  # noqa: BLE001
        return None


# The egress layers whose records are a request the upstream answered with an error or that never got
# an answer: the shared http helpers and the direct layer ("http.get", "http.direct",
# "http.impersonated_get", ...) and the curl_cffi entry point ("curl.get"). "http.retry_transient" is
# a retried attempt (the last attempt's failure is noted on its own) and "http.curl_tier_retry" a
# request the libcurl tier served.
_UPSTREAM_LAYERS = ("http.", "curl.")
_NOT_UPSTREAM = frozenset({"http.retry_transient", "http.curl_tier_retry"})
_UPSTREAM_HEAD = 200   # characters of the error text kept as the upstream's head


def upstream_failure(records: Optional[list]) -> Optional[dict]:
    """The last failed request of one run as the egress layer recorded it: an answer of 400 or more,
    or an exception with no answer (a connection that could not be made, a timeout). ``records`` are
    what ``note`` made (a ``tap`` of the run); one made in a ``second_try`` counts only when the source's own
    way has none. A gate that sent nothing, an SSRF refusal and a 2xx whose body would not parse are not
    upstream failures. Returns ``{helper, status?, method?, url, retry_after?, head?, second_try?, record}``
    (``url`` without its query string, ``head`` the first characters of the error body, else of the
    exception; ``record`` the note itself), or None. Never raises."""
    try:
        latest_first = [rec for rec in reversed(records or []) if isinstance(rec, dict)]
        for rec in sorted(latest_first, key=lambda rec: bool(rec.get("second_try"))):
            helper = str(rec.get("helper") or "")
            if not helper.startswith(_UPSTREAM_LAYERS) or helper in _NOT_UPSTREAM:
                continue
            status = rec.get("status")
            if isinstance(status, int) and status >= 400:
                pass
            elif status is None and rec.get("exc"):
                pass
            else:
                continue
            url = str(rec.get("url") or "")
            out: dict = {"helper": helper, "url": url.split("?", 1)[0].split("#", 1)[0]}
            if status is not None:
                out["status"] = status
            if rec.get("method"):
                out["method"] = rec["method"]
            if rec.get("retry_after"):
                out["retry_after"] = rec["retry_after"]
            head = str(rec.get("body") or rec.get("exc") or "").strip()
            if head:
                out["head"] = head[:_UPSTREAM_HEAD] + ("…" if len(head) > _UPSTREAM_HEAD else "")
            if rec.get("second_try"):
                out["second_try"] = True
            out["record"] = rec
            return out
        return None
    except Exception:  # noqa: BLE001
        return None


def failure_reason(captures: list, *, fallback: str) -> str:
    """Format the latest captured egress failure for an operator-facing status message.

    A response status is a different fact from no response. The body is already bounded and
    redacted by ``note``; an exception capture already contains its type and message. This helper
    only formats those stored facts and never performs I/O or judgment.
    """
    try:
        if not captures:
            return fallback
        observed = captures[-1] if isinstance(captures[-1], dict) else {}
        status = observed.get("status")
        body = observed.get("body")
        exc = observed.get("exc")
        if status is not None:
            detail = f"HTTP {status}"
            if body:
                detail += f": {body}"
            return detail
        if exc:
            return f"request failed ({exc})"
        return "request failed without an observed response"
    except Exception:  # noqa: BLE001
        return fallback

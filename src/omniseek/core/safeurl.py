"""SSRF-hardened fetch for an ATTACKER-INFLUENCEABLE URL: the core-leaf pinned-per-hop fetcher.

``safe_fetch`` is OmniSeek's ONE hardened fetch primitive for a URL an adversary chose: a
candidate-source URL the curator probes, OR an arbitrary user/page URL no adapter claims that
web_fallback must read. It OWNS its httpx client (cookieless, redirect-disabled, trust_env=False)
instead of wrapping http._arequest_capped (which forces the shared pool + follow_redirects=True + a
COMPRESSED-bytes cap: all wrong for an attacker host). It scheme-allowlists http/https, rejects
userinfo + non-80/443 ports on the FINAL pinned connection, resolves the host and validates EVERY
resolved IP, then CONNECTS TO THE PINNED IP literal (defeating DNS-rebind), walks redirects manually
re-validating each hop, caps on DECODED bytes (defeating a gzip bomb) AND a raw cap, and honors
cache.cache_only().

This is a CORE LEAF module: it imports ONLY core (_netguard / cache / http / httpx / socket /
ipaddress), never curator, so both the curator probe path (curator.probe re-exports safe_fetch +
its helpers) and the mainline web_fallback path depend on it with no import cycle. Every SSRF
DECISION (URL shape, per-IP block, host-suffix denylist) delegates to _netguard; safeurl carries
only the RESOLUTION + connect mechanics (its own socket.getaddrinfo so it can pin the IP literal it
connects to) plus the thin wrappers that forward to _netguard, so the guard never forks.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Optional
from urllib.parse import urljoin

import anyio
import httpx

from omniseek.core import _netguard, backup_route, cache, egress_proxy, http, portal, upstreams

# ── SSRF guard: DELEGATED to omniseek.core._netguard (ONE guard, shared with the mainline egress) ──
# The URL-shape (scheme/userinfo/port), IP-block, and host-suffix DECISIONS all live in _netguard.
# safeurl keeps only the RESOLUTION + connect
# mechanics below (its own socket.getaddrinfo so it can pin the IP literal it connects to), and the
# thin wrappers here forward to _netguard so the two paths can never drift. The 198.18.0.0/15
# fake-IP-proxy allowance + every private/loopback/link-local/reserved block now come from there.

# Caps. max_bytes is a DECODED cap (gzip-bomb defense); a separate raw cap refuses a body
# whose COMPRESSED size already exceeds the budget before we ever decode it.
_DEFAULT_MAX_BYTES = 5 * 1024 * 1024


def _ip_is_blocked(ip: "ipaddress.IPv4Address | ipaddress.IPv6Address") -> bool:
    """True iff this resolved IP is in a range we must never connect to. Delegates to _netguard
    (unwraps IPv4-mapped IPv6, allows the fake-IP proxy pool, blocks private/loopback/...)."""
    return _netguard.ip_is_blocked(ip)


def _host_suffix_blocked(host: str) -> bool:
    """True iff ``host`` is on the literal denylist. Delegates to _netguard."""
    return _netguard.host_suffix_blocked(host)


def _resolve_safe_ip(host: str) -> "tuple[Optional[str], Optional[int], Optional[str]]":
    """Resolve ``host`` and validate EVERY returned IP. Returns (safe_ip_literal, family, None)
    on success, or (None, None, blocked_reason) on any failure / a blocked IP. Resolve-once,
    pin-the-IP: the caller CONNECTS to the returned literal IP (not the hostname), which closes
    the DNS-rebind/TOCTOU window (a 2nd lookup at connect time can't swap in a private IP).

    THIN FORWARD to _netguard._resolve_safe_ip: a re-implemented COPY of that resolve+validate loop
    would NOT inherit a future _netguard hardening (a new blocked range, a rebind-form fix). Forwarding
    makes the resolution + per-IP decision live ONCE in the shared guard. It stays a module-level
    name (not an import alias) so safe_fetch calls it by name and curator goldens that monkeypatch
    safeurl/probe._resolve_safe_ip still rebind a live name safe_fetch uses; and it calls
    _netguard._resolve_safe_ip FRESH each time so a patch of THAT name is seen here too. The shared
    socket module (probe/safeurl/_netguard all `import socket`) means a getaddrinfo monkeypatch still
    lands: _netguard.socket IS safeurl.socket, so the pinned-IP contract is byte-for-byte preserved."""
    return _netguard._resolve_safe_ip(host)


def _validate_url_shape(url: str) -> "tuple[Optional[dict], Optional[str]]":
    """Validate scheme / userinfo / port on a single URL. Returns (parsed_parts, None) or
    (None, blocked_reason). Checked on EVERY hop (input + each redirect target). Delegates to
    _netguard so the shape rules match the mainline egress guard exactly."""
    return _netguard.validate_url_shape(url)


def _blocked(reason: str, status: Optional[int] = None, chain: Optional[list] = None) -> dict:
    return {"ok": False, "status": status, "bytes": 0, "text": "", "final_url": "",
            "redirect_chain": chain or [], "content_type": None, "blocked_reason": reason}


async def _aread_capped(resp: httpx.Response, max_bytes: int) -> "tuple[Optional[bytes], Optional[str]]":
    """Read the body, aborting on EITHER cap: DECODED bytes (iter_bytes handles gzip/deflate/
    br/zstd) > max_bytes (gzip-bomb defense), OR raw compressed bytes > max_bytes (refuse a body
    whose compressed size alone already blows the budget). Returns (decoded_bytes, None) or
    (None, 'oversize')."""
    decoded = bytearray()
    raw_total = 0
    # raw_total tracks compressed wire bytes; if the COMPRESSED stream already exceeds the cap we
    # never finish decoding. httpx exposes the raw stream length via num_bytes_downloaded.
    try:
        async for chunk in resp.aiter_bytes():
            decoded += chunk
            if len(decoded) > max_bytes:
                return None, "oversize"
            raw_total = resp.num_bytes_downloaded
            if raw_total > max_bytes:
                return None, "oversize"
    except Exception:  # noqa: BLE001: a stream error mid-read is a failed fetch, not a body
        return None, "oversize"
    return bytes(decoded), None


def safe_fetch(url: str, **kwargs) -> dict:
    """Sync entry for a caller on a thread: ``asafe_fetch`` on the event loop (portal.call)."""
    return portal.call(asafe_fetch, url, **kwargs)


async def asafe_fetch(url: str, *, method: str = "GET", render: bool = False,
                      timeout_total: float = 20.0, max_bytes: int = _DEFAULT_MAX_BYTES,
                      max_redirects: int = 5) -> dict:
    """Fetch an ATTACKER-INFLUENCEABLE candidate URL and return FACTS, fail-closed.

    Owns its client (NOT http._arequest_capped/_aget_client). Returns:
        {"ok", "status", "bytes", "text", "final_url", "redirect_chain", "content_type",
         "blocked_reason": one of private_ip|bad_scheme|oversize|timeout|dns|userinfo|
                           bad_port|redirect_loop|cache_only|fetch_error|rate_gate|None}
    (rate_gate: a hop to a declared upstream whose gate did not admit it in time; nothing sent)
    A blocked fetch is RECORDED; it never silently judges the candidate. ``render`` is accepted
    for signature parity but phase 1 NEVER drives a browser here (anonymous stranger only, no CDP).

    SAFE_FETCH BOUNDARY (the SSRF pass): safe_fetch hardens the PROBE-TIME fetch ONLY -- the
    one fetch OmniSeek makes at a candidate URL before any verdict. The POST-ADMISSION recurring
    fetch a family adapter makes once a source is live (org_watch / page_watch / news_scraper /
    render) goes through the NORMAL fetcher and is NOT IP-pinned by this guard. That is exactly why
    those families are in apply._NEVER_AUTO_FAMILIES (never auto-applied) and why an admit of one
    must consciously acknowledge the unguarded recurring fetch (server.omniseek_curator_decide requires
    baseline_ref.recurring_fetch_acknowledged for a first-seen host in that subclass). Routing the
    enrich/OpenAlex resolution hosts through a fixed-API host allowlist is a flagged follow-up
    hardening (the id regexes constrain path injection today), not a blocker.
    """
    # cache.cache_only() (cache_only=True): do ZERO live egress.
    if cache.cache_only():
        return _blocked("cache_only")

    parts, reason = _validate_url_shape(url)
    if reason is not None:
        return _blocked(reason)

    chain: list = []
    current_url = url
    seen: set = set()

    client = backup_route.install(httpx.AsyncClient(   # the airport-down backup route (fake-ip pins by name)
        follow_redirects=False,           # we walk redirects MANUALLY, re-validating each hop
        cookies={},                       # no cookies, ever
        headers={"User-Agent": http.USER_AGENT},
        timeout=httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0),
        trust_env=False,                  # no Authorization from netrc / etc. (a proxy: egress_proxy, per hop)
        max_redirects=0,
        event_hooks=http.aprogress_hooks(),  # the body's progress renews the gates' leases
    ))
    # The declared gates of the host this fetch is on (upstreams.AsyncHopGates, the ONE redirect rule): a
    # hop to the same host continues the same visit, a hop to another host lets go of the last host's
    # gates and takes its own. Held until the fetch returns.
    gates = upstreams.AsyncHopGates(request_s=timeout_total)   # a request's own time, for the leases
    try:
        for _hop in range(max_redirects + 1):
            parts, reason = _validate_url_shape(current_url)
            if reason is not None:
                return _blocked(reason, chain=chain)
            host = parts["host"]
            port = parts["port"]
            scheme = parts["scheme"]

            # the lookup blocks (getaddrinfo): off the loop
            safe_ip, _family, reason = await anyio.to_thread.run_sync(_resolve_safe_ip, host,
                                                                      limiter=portal.IO_LANE)
            # Behind this computer's own proxy (eye.egress_proxy) the request goes by name and the proxy
            # does the lookup, so a name this side cannot resolve still goes out; one that resolves to a
            # private address here is refused all the same.
            proxied = await egress_proxy.afor_url(f"{scheme}://{host}/") is not None
            if reason is not None and not (proxied and reason == "dns"):
                return _blocked(reason, chain=chain)

            # Pin the connection to the validated IP literal; carry the Host header + (for TLS)
            # the SNI hostname so the server still routes correctly. This defeats DNS-rebind:
            # the guard validated THIS ip, and THIS ip is exactly what we connect to.
            to = host if proxied else safe_ip
            authority = f"[{to}]:{port}" if ":" in to else f"{to}:{port}"   # an IPv6 literal needs brackets
            pinned_url = f"{scheme}://{authority}{parts['path'] or '/'}"
            if parts["query"]:
                pinned_url += "?" + parts["query"]

            req_headers = {"Host": host}
            _declared_ua = upstreams.user_agent_for(host)   # this hop's host may declare one
            if _declared_ua:
                req_headers["User-Agent"] = _declared_ua
            extensions = {}
            if scheme == "https":
                # sni_hostname makes the TLS handshake present the real host while we connect to
                # the pinned IP: required for SNI-based virtual hosts + cert validation.
                extensions = {"sni_hostname": host}

            try:
                # A hop to a DECLARED upstream takes its gates like any other egress (a no-op for an
                # undeclared host, i.e. almost every candidate URL, and for a same-host redirect).
                # Not admitted in time -> blocked_reason "rate_gate": nothing was sent.
                await gates.enter(f"{scheme}://{host}/")
            except upstreams.UpstreamBusy:
                return _blocked("rate_gate", chain=chain)
            try:
                async with client.stream(method, pinned_url, headers=req_headers,
                                         extensions=extensions, timeout=timeout_total) as resp:
                    # every response on its own host, by its real name (the wire URL is the pinned
                    # IP): readings, and a Retry-After defers its gates (design decision 2026-09-29)
                    upstreams.observe_response(current_url, resp)
                    status = resp.status_code
                    # Redirect? re-validate the Location target as a brand-new untrusted URL.
                    if status in (301, 302, 303, 307, 308) and "location" in resp.headers:
                        loc = resp.headers["location"]
                        nxt = urljoin(current_url, loc)  # resolve relative against the CURRENT url
                        if nxt in seen:
                            return _blocked("redirect_loop", status=status, chain=chain)
                        seen.add(nxt)
                        chain.append({"from": current_url, "to": nxt, "status": status})
                        current_url = nxt
                        continue  # next hop re-runs the FULL guard at the top of the loop
                    # Terminal response: read the body under both caps.
                    body, oversize = await _aread_capped(resp, max_bytes)
                    if oversize is not None:
                        return _blocked(oversize, status=status, chain=chain)
                    ctype = resp.headers.get("content-type")
                    text = ""
                    if method.upper() != "HEAD" and body:
                        try:
                            enc = resp.encoding or "utf-8"
                            text = body.decode(enc, errors="replace")
                        except (LookupError, ValueError):
                            text = body.decode("utf-8", errors="replace")
                    return {
                        "ok": True,
                        "status": status,
                        "bytes": len(body or b""),
                        "text": text[:max_bytes],         # length-bounded attacker string
                        "final_url": current_url[:2048],
                        "redirect_chain": chain,
                        "content_type": (ctype[:200] if ctype else None),
                        "blocked_reason": None,
                    }
            except httpx.TimeoutException as exc:
                if isinstance(exc, httpx.ConnectTimeout):  # never connected: nothing was sent
                    await gates.close(unsent=True)
                return _blocked("timeout", chain=chain)
            except httpx.HTTPError as exc:
                if isinstance(exc, httpx.ConnectError):  # never connected: nothing was sent
                    await gates.close(unsent=True)
                return _blocked("fetch_error", chain=chain)
        # Exhausted max_redirects without a terminal response.
        return _blocked("redirect_loop", chain=chain)
    finally:
        await gates.close()
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            pass


async def awalk_redirects_revalidated(client: "httpx.AsyncClient", method: str, url: str, *,
                                      max_redirects: int = 10,
                                      headers: Optional[dict] = None,
                                      gates: "Optional[upstreams.AsyncHopGates]" = None) -> "httpx.Response":
    """Walk redirects MANUALLY on a follow_redirects=False client, re-validating EVERY hop's target
    via _netguard.security_block_reason BEFORE connecting. Returns the FINAL non-3xx httpx.Response
    with its body still UNREAD (the caller reads/streams then closes it), or RAISES
    RuntimeError("refused SSRF-class url (<reason>): <url>") on a blocked hop (or on redirect
    exhaustion). Reuses _netguard for EVERY decision; this only sequences the hops (no forked guard).

    The shared per-hop guard for the two in-band-bytes callers that use their OWN httpx (NOT the
    IP-pinning safe_fetch): docreader._download (streams a document to a temp file) and
    docreader.view_image_urls (buffers image bytes). Following redirects BLINDLY
    (follow_redirects=True) makes an attacker-influenceable URL that 302s to 169.254.169.254 / 127.0.0.1
    an SSRF/exfil oracle. This closes that with a _netguard check on each resolved Location.

    It deliberately does NOT IP-pin like safe_fetch: those callers never pinned, and per-hop
    security_block_reason matches their existing initial-URL guard and the mainline http egress; the
    arbitrary-user-URL lane that warrants full pinning already goes through safe_fetch. Streamed
    vs buffered final-body handling stays in each caller; only the hop walk is shared.

    ``gates`` (an ``upstreams.AsyncHopGates`` the caller holds until it has read the body): every hop goes
    through the redirect rule, so a hop to a declared host takes that host's gates (raising
    ``upstreams.UpstreamBusy``, nothing sent, when they cannot admit it in time)."""
    current = url
    for _hop in range(max_redirects + 1):
        blk = await anyio.to_thread.run_sync(_netguard.security_block_reason, current,
                                             limiter=portal.IO_LANE)
        if blk is not None:
            raise RuntimeError(f"refused SSRF-class url ({blk}): {current[:120]}")
        if gates is not None:
            await gates.enter(current)
        # a hop to a host whose upstream declares a User-Agent sends that one (upstreams.json)
        req = client.build_request(method, current,
                                   headers=upstreams.with_declared_user_agent(current, headers))
        # follow_redirects=False EXPLICITLY: the per-hop _netguard check above is the ONLY redirect
        # authority, so the primitive stays safe even if a future caller hands it a client built with
        # follow_redirects=True (never let httpx auto-follow past the guard).
        resp = await client.send(req, stream=True, follow_redirects=False)
        upstreams.observe_response(current, resp)   # every response on its own host (ruling 2026-09-29)
        if resp.status_code in (301, 302, 303, 307, 308) and "location" in resp.headers:
            loc = resp.headers["location"]
            await resp.aclose()                # drop the 3xx before connecting to the next hop
            current = urljoin(current, loc)    # resolve relative Location against the CURRENT url
            continue
        return resp                            # final non-3xx: caller owns read + close
    raise RuntimeError(f"refused SSRF-class url (redirect_loop): {url[:120]}")


def _connect_timeout_s(request: "httpx.Request") -> float:
    """The request's own connect timeout (httpx keeps its timeouts in the request's extensions), the
    bound of its name lookup; portal.IO_HOP_BUDGET_S when it has none."""
    t = (request.extensions or {}).get("timeout") or {}
    v = t.get("connect") if isinstance(t, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else portal.IO_HOP_BUDGET_S


class AsyncSSRFGuardTransport(httpx.AsyncBaseTransport):
    """An httpx transport wrapper that _netguard-validates EVERY request URL before delegating.

    httpx re-invokes the client's transport ONCE PER REQUEST, including once per redirect hop (the
    redirect loop calls transport.handle_request for each hop). So wrapping the real transport here
    enforces SSRF on EVERY hop while httpx keeps owning redirect method/body/cookie semantics (no
    manual redirect walk, no reimplementing 303->GET / 307-body rules). This is the mainline per-hop
    redirect-SSRF closure for the shared pooled client (http._aget_client): it only refuses a blocked
    hop's connection, so a 302 -> 169.254.169.254 / a private IP is never followed and its body is
    never delivered, for this and every other http.aget / aget_json / apost_json caller at once.

    It raises httpx.ConnectError (a RequestError subclass httpx will NOT retry, and that
    http._arequest_capped's except already turns into None: the adapter failure contract).

    IP-PINNED (the rebind TOCTOU is now closed on the mainline too, not only in safe_fetch): it
    resolves + validates ONCE via _netguard.resolve_pin, then rewrites the request URL to the checked
    IP LITERAL so the wrapped transport connects to exactly that IP (a second getaddrinfo at connect
    can't swap in a private IP). The real host is preserved for correctness: the Host header (httpx
    already set it from the original URL) routes vhosts, and sni_hostname keeps TLS SNI + cert
    validation on the real name; the original URL is RESTORED before returning so a relative-redirect
    Location still resolves against the real host, and each redirect hop re-pins. Every SSRF decision
    delegates to _netguard so the guard never forks; an unresolvable host is NOT pinned (dns is not a
    security block) and passes through so the wrapped transport surfaces its own DNS error.

    Behind this computer's own proxy (eye.egress_proxy) nothing is pinned either: the proxy makes the
    connection and looks the name up. The check before it stays (a private address is refused)."""

    def __init__(self, wrapped: "httpx.AsyncBaseTransport") -> None:
        self._wrapped = wrapped

    async def handle_async_request(self, request: "httpx.Request") -> "httpx.Response":
        # OFF-LOOP: resolve_pin does getaddrinfo per hop (a BLOCKING syscall). On the async client
        # this would run ON the loop, so a slow/cold DNS would freeze EVERY coroutine. Push it to a worker
        # thread; the pin rewrite itself is pure CPU on the loop.
        # Bounded: by the request's own connect timeout, the phase DNS belongs to (httpx's
        # timeouts cover only what httpcore does, not this hop); past it the request fails as a connect
        # timeout instead of waiting for a slot of the IO lane without end, holding its gate permits.
        _cap = _connect_timeout_s(request)
        proxied = await egress_proxy.afor_url(str(request.url)) is not None
        done, pinned = await portal.run_io(_netguard.resolve_pin, str(request.url), budget=_cap)
        if not done and not proxied:
            raise httpx.ConnectTimeout(
                f"name lookup did not finish within the {_cap:g}s connect timeout: {str(request.url)[:120]}",
                request=request)
        ip, host, reason = pinned if done else (None, None, "dns")
        if reason is not None and reason != "dns":
            raise httpx.ConnectError(
                f"refused SSRF-class url ({reason}): {str(request.url)[:120]}", request=request)
        # Every hop its own name: httpx hands a redirect the previous hop's extensions, so until 2026-12-02
        # (setdefault) the whole chain kept the first host's name, and a redirect to another host was
        # greeted with the wrong SNI and checked against the wrong certificate name (sshrc-crsh.canada.ca
        # answered 403; a certificate that names only its own host failed the handshake).
        own = {k: v for k, v in request.extensions.items() if k != "sni_hostname"}
        if ip is None or proxied:   # this computer's own proxy is given the name and looks it up itself
            request.extensions = own
            return await self._wrapped.handle_async_request(request)
        original_url = request.url
        request.url = original_url.copy_with(host=ip)
        request.extensions = {**own, "sni_hostname": host}
        try:
            return await self._wrapped.handle_async_request(request)
        finally:
            request.url = original_url

    async def aclose(self) -> None:
        await self._wrapped.aclose()

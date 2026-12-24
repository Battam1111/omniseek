"""OmniSeek's backup route for when the whole airport is down.

OmniSeek's requests set no proxy: they leave through the proxy app's TUN, and the app's rules send every
foreign host to ONE airport node (where.PROXY_SELECTOR). The exit-node sweep (eye.exit_node) only picks
among airport nodes and only runs after the six-hourly source check. So when the airport's line fails as
a whole (12-03 15:50 to 17:41, its IEPL line down) OmniSeek's foreign sources have no route at all, while
the second exit own_egress still works: the seventh member of its fallback group (state.json ``group``,
own-egress-auto) is a tunnel to the relay host that does not go through the airport.

When the airport is down. own_egress's own health checks (every 60 s, through each member) decide which
member its fallback group uses. Its ``now`` being the relay member (state.json ``relay_sg.name``) or the
last-resort group (``last_group``) means none of the six airport groups before them answers: the
airport is down. That reading comes from own_egress's control socket (``control_sock``) and is kept for
60 s, own_egress's own check interval. A reading that cannot be made counts as "not down".

What takes the backup route. Only the small requests (the inventory of 12-03, rows 1 to 5, 7, 8 and 10):
the shared pool of eye.http, ``adirect`` and ``AsyncHopClient``, the modules' own pooled clients
(_github, _openalex, core, bluesky), safeurl.safe_fetch, and the libcurl tier (get_impersonated, the
transport fallback of the shared helpers, eye.curl). A request among them that fails on the default
route before anything was sent (no connection, TLS failed, or the connect timed out) while the airport
is down is sent once more through own_egress's mixed port (state.json ``mixed``). A host that once got an
answer that way goes straight there for as long as the airport stays down; the first reading that says
it is back forgets them all. Nothing else changes: the SSRF guard of the shared pool wraps this layer (the
proxied attempt is checked like the first one), and a request pinned to a real public IP (the guard's
rebind protection) does not take the route, since an HTTP proxy's tunnel cannot keep that pin and still
check the certificate by name (httpcore sends the tunnel's TLS to the URL's host). The proxy app's
fake-ip addresses are not real pins (see _netguard.resolve_pin): those go by name.

What does not. The large downloads (documents and images, the download_to_file tier, yt-dlp, ffmpeg,
bilibili's streams: through the relay member they would fill its narrow line and
spend the tunnel's monthly allowance), the logged-in browsers, and OmniSeek's measuring and diagnostic
paths. They fail as before; while the airport is down their failure reason says so (``annotate``,
``with_reason``, EXCLUDED).

Never sent into the mixed port unconditionally: it has no DIRECT rule, so a domestic host sent there
would leave the country. Domestic hosts go DIRECT on the default route and keep working when the
airport is down, so they never reach the retry. While the airport is up nothing here runs: the default
route's failure is raised as it was, and the one extra step is reading the control socket (local, once
per 60 s, only after such a failure).

Every request sent this way leaves one line in ``<eye state>/backup-route.jsonl``: when, host, source
(or who asked), how (httpx or libcurl), bytes of the body (httpx: as received, before content decoding;
libcurl: decoded), HTTP status, whether it worked (an answer below 400). The tunnel's own traffic is still
counted on relay's side (its monthly quota file).

The standby drill (``drill``, after exit_node.standby_drill's own walk, every source-health run while the
airport is up): the judgment with the airport taken as down for that one call must choose own_egress's
mixed port; one GET through the relay member's own port must answer; the judgment without the
assumption must say the airport is back. It changes nothing kept here. The result goes into
<state>/exit-node-standby.json (``backup_route``) for the scheduled standby check.
"""

from __future__ import annotations

import contextlib
import contextvars
import ipaddress
import json
import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

import httpx

from omniseek import where
from omniseek.core import egress_proxy

logger = logging.getLogger(__name__)

EXCLUDED = "机场全断，这条路不走备用"
TTL_S = 60.0            # own_egress's health-check interval: a fresher reading would not say more
_CTL_TIMEOUT_S = 2.0    # a local socket: anything slower counts as "cannot read", i.e. not down
LEDGER = "backup-route.jsonl"
_LEDGER_MAX_BYTES = 4 * 1024 * 1024   # then it becomes backup-route.jsonl.1 (one old file kept)

_lock = threading.Lock()
_reading: Optional[tuple] = None      # (monotonic when read, down, mixed proxy URL or None, own_egress now)
_hosts: set = set()                   # hosts that answered through the backup route while down
_ledger_lock = threading.Lock()
_source_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_backup_source", default=None)


# ── is the airport down ────────────────────────────────────────────────────────────────────────────

def _own_egress_st() -> tuple:
    """(own_egress's state.json as a dict or None, why it could not be read)."""
    path = where.own_egress_state()
    try:
        st = json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError) as exc:
        return None, f"state.json: {type(exc).__name__}"
    return (st, "") if st else (None, "no own_egress")


def _fallbacks(st: dict) -> set:
    """own-egress-auto's members that mean "the airport is down": the relay exit and the last resort."""
    return {n for n in ((st.get("relay_sg") or {}).get("name"), st.get("last_group")) if n}


def _read_own_egress(assume_down: bool = False) -> tuple:
    """(down, proxy URL, own_egress's ``now`` or why it could not be read), read now. ``assume_down`` takes
    the airport as down for this one call whatever ``now`` says (the standby drill, ``drill``); the reading
    itself is made as always and nothing is kept. Every other caller leaves it off."""
    st, why = _own_egress_st()
    if not st:
        return False, None, why
    sock, group, mixed = st.get("control_sock"), st.get("group"), st.get("mixed")
    fallbacks = _fallbacks(st)
    if not (sock and group and mixed and fallbacks):
        return False, None, "state.json lacks control_sock, group, mixed, relay_sg or last_group"
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://own-egress",
                          timeout=_CTL_TIMEOUT_S, trust_env=False) as c:
            r = c.get("/proxies/" + quote(group, safe=""))
            r.raise_for_status()
            now = r.json().get("now")
    except Exception as exc:  # noqa: BLE001 (cannot read: not down)
        return False, None, f"control socket: {type(exc).__name__}"
    return assume_down or now in fallbacks, f"http://127.0.0.1:{int(mixed)}", now


def _current() -> tuple:
    """The kept reading (down, proxy, now), read again when older than TTL_S."""
    global _reading
    r = _reading
    if r is not None and time.monotonic() - r[0] < TTL_S:
        return r[1:]
    with _lock:
        r = _reading
        if r is not None and time.monotonic() - r[0] < TTL_S:
            return r[1:]
        down_, proxy, now = _read_own_egress()
        was_down = bool(r and r[1])
        if down_ != was_down:
            logger.warning("backup_route: airport %s (own_egress %s)", "down" if down_ else "back", now)
        if not down_:
            _hosts.clear()
        _reading = (time.monotonic(), down_, proxy if down_ else None, now)
        return _reading[1:]


def _fresh() -> bool:
    r = _reading
    return r is not None and time.monotonic() - r[0] < TTL_S


def down() -> bool:
    """Whether the airport is down (own_egress fell to its relay or last-resort member). Blocks on the
    control socket at most once per TTL_S; on the event loop use ``adown``."""
    return bool(_current()[0])


async def _acurrent() -> tuple:
    if _fresh():
        return _current()
    import anyio
    from omniseek.core import portal
    return await anyio.to_thread.run_sync(_current, limiter=portal.IO_LANE)


async def adown() -> bool:
    return bool((await _acurrent())[0])


def reading() -> dict:
    """The kept reading, for a report: {down, proxy, own_egress_now, age_s} (reads one if none is kept)."""
    down_, proxy, now = _current()
    return {"down": down_, "proxy": proxy, "own_egress_now": now,
            "age_s": round(time.monotonic() - _reading[0], 1) if _reading else None}


# ── which failures, which requests ─────────────────────────────────────────────────────────────────

def _httpx_unsent(exc: BaseException) -> bool:
    """No connection, TLS failed, or the connect timed out: nothing was sent."""
    return (isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            and not str(exc).startswith("refused SSRF-class url"))


# libcurl: could not resolve, could not connect, TLS handshake failed; a timeout only when it was the
# connect's (code 28 says "Connection timed out", "Resolving timed out" or "SSL connection timeout").
_CURL_UNSENT = frozenset({6, 7, 35})
_CURL_CONNECT_TIMEOUT = ("connection timed out", "resolving timed out", "ssl connection timeout")


def _curl_unsent(exc: BaseException) -> bool:
    code = int(getattr(exc, "code", 0) or 0)
    if code in _CURL_UNSENT:
        return True
    return code == 28 and any(m in str(exc).lower() for m in _CURL_CONNECT_TIMEOUT)


def _fake_ip(host: str) -> Optional[bool]:
    """True: an address of the proxy app's fake-ip range; False: another IP literal; None: a name."""
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return None
    from omniseek.core import _netguard
    return any(ip in net for net in _netguard._ALLOW_NETS)


def _named(request: httpx.Request) -> str:
    """The host a request is for. A pinned request (safeurl pins every direct hop) carries the checked
    address in its URL and the name in ``sni_hostname`` or the Host header; the URL's own host when it
    names nothing else."""
    host = request.url.host
    if _fake_ip(host) is None:
        return host.lower()
    named = request.extensions.get("sni_hostname") or request.headers.get("host", "")
    named = named.rsplit(":", 1)[0] if named.count(":") == 1 else named
    return named.lower() if named and _fake_ip(named) is None else host


def _by_name(request: httpx.Request) -> Optional[str]:
    """The host a request goes to by name, or None when it may not take the backup route (a real IP
    pin, an IP literal, not http(s))."""
    if request.url.scheme not in ("http", "https") or _fake_ip(request.url.host) is False:
        return None
    name = _named(request)
    return name if _fake_ip(name) is None else None


def _remembered(host: Optional[str]) -> bool:
    return bool(host) and host in _hosts


# ── the ledger ─────────────────────────────────────────────────────────────────────────────────────

@contextlib.contextmanager
def source(name: Optional[str]):
    """Inside this block a backup-route request is written down under source ``name``."""
    token = _source_var.set(name or None)
    try:
        yield
    finally:
        try:
            _source_var.reset(token)
        except (ValueError, RuntimeError):
            pass


def _who() -> str:
    name = _source_var.get()
    if name:
        return name
    try:
        from omniseek.core import _guard
        return _guard.current_initiator() or "?"
    except Exception:  # noqa: BLE001
        return "?"


def ledger_path():
    return where.state() / LEDGER


def _record(host: str, via: str, *, ok: bool, nbytes: int = 0, status: Optional[int] = None,
            error: str = "", who: Optional[str] = None) -> None:
    """One line of the ledger (never raises)."""
    line = {"at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"), "host": host,
            "source": who or _who(), "via": via, "bytes": int(nbytes), "ok": bool(ok)}
    if status is not None:
        line["status"] = status
    if error:
        line["error"] = error[:200]
    try:
        path = ledger_path()
        with _ledger_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                if path.stat().st_size > _LEDGER_MAX_BYTES:
                    os.replace(path, path.with_name(LEDGER + ".1"))
            except FileNotFoundError:
                pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 (the ledger must never break the request it describes)
        logger.warning("backup_route: ledger write failed: %s", exc)


# ── httpx ──────────────────────────────────────────────────────────────────────────────────────────

_proxied: dict = {}   # (proxy URL, one-connection, the main route) -> the shared proxied transport
_proxied_lock = threading.Lock()


def _release_failed_tunnels(t: httpx.AsyncHTTPTransport) -> httpx.AsyncHTTPTransport:
    """Close a tunnel whose handshake with the site failed, so that its place in the pool comes back.

    httpcore (1.0.9, the newest when this was written; encode/httpcore discussion 921) leaves such a
    connection in state ACTIVE, neither closed nor idle, and the pool never drops it. Every site that fails
    its TLS handshake or times out in it then holds one of the 64 places for good: on 12-09 and 12-14, with
    the airport down, the first half hour's failures filled the pool and every later request ended in
    PoolTimeout (12-14: 337 of them until 17:47, five hours, not one answer). To drop this once httpcore
    closes the connection itself: AsyncTunnelHTTPConnection.handle_async_request, around start_tls."""
    pool = t._pool
    make = pool.create_connection

    def create(origin: Any) -> Any:
        conn = make(origin)
        send = conn.handle_async_request

        async def handle(request: Any) -> Any:
            try:
                return await send(request)
            except BaseException:   # a cancelled handshake leaves it behind the same way
                if not getattr(conn, "_connected", True):   # plain http goes without a tunnel: no such attribute
                    import anyio
                    with anyio.CancelScope(shield=True), contextlib.suppress(Exception):
                        await conn.aclose()
                raise

        conn.handle_async_request = handle
        return conn

    pool.create_connection = create
    return t


def _proxied_transport(proxy: str, one_connection: bool, main: bool = False) -> httpx.AsyncHTTPTransport:
    """``main``: every request leaves this way (this computer's own proxy), so the pool is as large as the
    shared pool of eye.http it stands in for."""
    key = (proxy, one_connection, main)
    t = _proxied.get(key)
    if t is None:
        with _proxied_lock:
            t = _proxied.get(key)
            if t is None:
                if one_connection:   # arXiv's "one connection at a time" holds on this route too
                    limits = httpx.Limits(max_connections=1, max_keepalive_connections=0, keepalive_expiry=0.0)
                elif main:
                    limits = httpx.Limits(max_keepalive_connections=64, max_connections=128, keepalive_expiry=30.0)
                else:
                    limits = httpx.Limits(max_keepalive_connections=16, max_connections=64, keepalive_expiry=30.0)
                t = _proxied[key] = _release_failed_tunnels(httpx.AsyncHTTPTransport(proxy=proxy, limits=limits))
    return t


class _CountedStream(httpx.AsyncByteStream):
    """A backup-route response body that writes its ledger line once it is closed."""

    def __init__(self, inner: Any, host: str, status: int, who: str) -> None:
        self._inner, self._host, self._status, self._who = inner, host, status, who
        self._n, self._err, self._done = 0, "", False

    async def __aiter__(self):
        try:
            async for chunk in self._inner:
                self._n += len(chunk)
                yield chunk
        except Exception as exc:
            self._err = f"{type(exc).__name__}: {exc}"
            raise

    async def aclose(self) -> None:
        try:
            await self._inner.aclose()
        finally:
            if not self._done:
                self._done = True
                _record(self._host, "httpx", ok=self._status < 400 and not self._err, nbytes=self._n,
                        status=self._status, error=self._err, who=self._who)


class AsyncBackupTransport(httpx.AsyncBaseTransport):
    """The default-route transport ``wrapped``, with the backup route behind it (module docstring). On a
    computer that sets a proxy (eye.egress_proxy) that proxy is the only route: neither applies.
    Closing it closes ``wrapped`` only; the proxied transports are shared and live with the process."""

    def __init__(self, wrapped: httpx.AsyncBaseTransport, *, one_connection: bool = False) -> None:
        self._wrapped = wrapped
        self._one = one_connection

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if egress_proxy.in_use():
            name = _named(request)
            own = await egress_proxy.afor_url(f"{request.url.scheme}://{name}/")
            if own:
                return await self._through(request, name, own, main=True)
        host = _by_name(request) if _hosts else None
        if _remembered(host):
            down_, proxy, _now = await _acurrent()
            if down_ and proxy and _remembered(host):
                try:
                    return await self._via(request, host, proxy)
                except Exception as exc:  # noqa: BLE001 (the backup failed: back to the default route)
                    if not _httpx_unsent(exc):
                        raise
                    _hosts.discard(host)
        try:
            return await self._wrapped.handle_async_request(request)
        except Exception as exc:
            if not _httpx_unsent(exc):
                raise
            host = _by_name(request)
            if host is None:
                raise
            try:
                down_, proxy, _now = await _acurrent()
            except Exception:  # noqa: BLE001 (cannot tell: not down)
                raise exc from None
            if not (down_ and proxy):
                raise
            try:
                resp = await self._via(request, host, proxy)
            except Exception as exc2:  # noqa: BLE001 (the backup failed too: the first failure stands)
                logger.info("backup_route: %s failed through %s too: %s", host, proxy, exc2)
                raise exc from None
            _hosts.add(host)
            return resp

    async def _through(self, request: httpx.Request, name: str, proxy: str, main: bool = False) -> httpx.Response:
        """``request`` through ``proxy`` by its name: a pinned address means nothing at the far end."""
        url, ext = request.url, request.extensions
        if url.host.lower() != name:
            request.url = url.copy_with(host=name)
            request.extensions = {k: v for k, v in ext.items() if k != "sni_hostname"}
        try:
            return await _proxied_transport(proxy, self._one, main).handle_async_request(request)
        finally:
            request.url, request.extensions = url, ext

    async def _via(self, request: httpx.Request, host: str, proxy: str) -> httpx.Response:
        who = _who()
        try:
            resp = await self._through(request, host, proxy)
        except Exception as exc:
            _record(host, "httpx", ok=False, error=f"{type(exc).__name__}: {exc}", who=who)
            raise
        logger.info("backup_route: %s answered %s through %s", host, resp.status_code, proxy)
        resp.stream = _CountedStream(resp.stream, host, resp.status_code, who)
        return resp

    async def aclose(self) -> None:
        await self._wrapped.aclose()


def wrap(transport: httpx.AsyncBaseTransport, *, one_connection: bool = False) -> AsyncBackupTransport:
    return AsyncBackupTransport(transport, one_connection=one_connection)


def install(client: httpx.AsyncClient) -> httpx.AsyncClient:
    """Put the backup route behind a client built without an explicit transport (httpx keeps its
    default one at ``_transport``). The proxies httpx read when it built the client (its mounts) are
    dropped: that reading is never renewed, and the transport put here asks eye.egress_proxy on every
    request."""
    t = getattr(client, "_transport", None)
    if isinstance(t, httpx.AsyncBaseTransport) and not isinstance(t, AsyncBackupTransport):
        client._transport = AsyncBackupTransport(t)
        client._mounts = {}
    return client


# ── libcurl ────────────────────────────────────────────────────────────────────────────────────────

def curl_send(url: str, send: Callable[[Optional[str]], Any]) -> Any:
    """``send(None)`` (the default route), or ``send(proxy)`` through the backup route (module
    docstring). Blocking: call it on a worker thread. ``send`` must not stream the body."""
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        host = ""
    eligible = bool(host) and _fake_ip(host) is None and url.lower().startswith(("http://", "https://"))
    if eligible and _remembered(host):
        down_, proxy, _now = _current()
        if down_ and proxy and _remembered(host):
            try:
                return _curl_via(host, proxy, send)
            except Exception as exc:  # noqa: BLE001
                if not _curl_unsent(exc):
                    raise
                _hosts.discard(host)
    try:
        return send(None)
    except Exception as exc:
        if not (eligible and _curl_unsent(exc)):
            raise
        try:
            down_, proxy, _now = _current()
        except Exception:  # noqa: BLE001
            raise exc from None
        if not (down_ and proxy):
            raise
        try:
            resp = _curl_via(host, proxy, send)
        except Exception as exc2:  # noqa: BLE001
            logger.info("backup_route: %s failed through %s too (libcurl): %s", host, proxy, exc2)
            raise exc from None
        _hosts.add(host)
        return resp


def _curl_via(host: str, proxy: str, send: Callable[[Optional[str]], Any]) -> Any:
    try:
        resp = send(proxy)
    except Exception as exc:
        _record(host, "curl", ok=False, error=f"{type(exc).__name__}: {exc}")
        raise
    status = getattr(resp, "status_code", None)
    try:
        nbytes = len(resp.content or b"")
    except Exception:  # noqa: BLE001
        nbytes = 0
    _record(host, "curl", ok=isinstance(status, int) and status < 400, nbytes=nbytes, status=status)
    logger.info("backup_route: %s answered %s through %s (libcurl)", host, status, proxy)
    return resp


# ── the paths that do not take it ──────────────────────────────────────────────────────────────────

def _answered(exc: Optional[BaseException]) -> bool:
    """The site answered (the failure carries an HTTP status): not the route's doing."""
    if exc is None:
        return False
    if isinstance(getattr(exc, "status", None), int):
        return True
    return isinstance(getattr(getattr(exc, "response", None), "status_code", None), int)


def with_reason(text: str, exc: Optional[BaseException] = None) -> str:
    """``text`` with EXCLUDED after it while the airport is down (for a path that does not take the
    backup route, at its failure; not when ``exc`` says the site answered). Blocks on the control
    socket at most once per TTL_S."""
    try:
        if text and EXCLUDED not in text and not _answered(exc) and down():
            return f"{text}（{EXCLUDED}）"
    except Exception:  # noqa: BLE001
        pass
    return text


def annotate(exc: BaseException) -> BaseException:
    """The same exception, its message ending in EXCLUDED while the airport is down (type and
    traceback unchanged, so every caller still catches and classifies it as before)."""
    try:
        if EXCLUDED in str(exc) or _answered(exc) or not down():
            return exc
        text = f"{exc}（{EXCLUDED}）"
        exc.args = (text,) + tuple(exc.args[1:])
        if isinstance(getattr(exc, "msg", None), str):
            exc.msg = text
        if isinstance(getattr(exc, "_message", None), str):   # playwright's Error
            exc._message = text
    except Exception:  # noqa: BLE001
        pass
    return exc


# ── the standby drill ──────────────────────────────────────────────────────────────────────────────

DRILL_URL = "https://api.github.com/zen"   # what own_egress's health checks and the other standby walks GET
_CURL = "/usr/bin/curl"


def _walk(url: str, socks: str, limit_s: float) -> dict:
    """One GET of ``url`` through the socks5 port ``socks`` (host:port; the name resolved at the far end),
    read to the end: status, bytes of the request and of the answer (headers and body) as curl counts
    them, seconds."""
    fmt = "%{http_code} %{size_request} %{size_header} %{size_download} %{time_total}"
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "")}   # no proxy variables
    t0 = time.monotonic()
    try:
        p = subprocess.run([_CURL, "-sS", "-o", "/dev/null", "--max-time", f"{limit_s:g}", "--socks5-hostname",
                            socks, "-w", fmt, url], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           env=env, timeout=limit_s + 10)
        code, sent, head, body, secs = p.stdout.split()
        out = {"status": int(code) or None, "bytes_out": int(sent), "bytes_in": int(head) + int(body),
               "secs": round(float(secs), 3)}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"status": None, "error": f"{type(exc).__name__}: {str(exc)[:120]}",
                "secs": round(time.monotonic() - t0, 3)}
    if not out["status"]:
        out["error"] = p.stderr.strip()[:160] or f"curl exit {p.returncode}"
    return out


def drill(limit_s: float, deadline: Optional[float] = None) -> dict:
    """Walk this route once while the airport is up (eye.exit_node.standby_drill runs it after its own,
    after every source-health run; 12-03 to 12-05 nothing had walked it since it went live).

      1. The judgment with the airport taken as down for this one call (``_read_own_egress(assume_down=True)``;
         the state file and the control socket are read as always): the proxy it chooses (``chose``:
         own_egress's mixed port, 7900) and own-egress-auto's real ``now`` (on a fallback member the airport is
         really down: ``main-down``, not drilled).
      2. One GET of DRILL_URL through the member own-egress-auto falls to when the airport is down, the
         relay exit (state.json ``relay_sg``: a socks5 node at 127.0.0.1:<port>, gen_config.rb), on its
         own port: while the airport is up, 7900 leaves on the airport, and moving own-egress-auto to relay
         would move the workers' exit with it. That own_egress picks this member itself is own_egress's own
         drill's.
      3. The judgment again without the assumption: it must say not down, back on the airport.
    Nothing kept here changes (the reading, the remembered hosts, the proxied transports, the ledger):
    OmniSeek's own requests meanwhile go on as before. Returns {at, url, outcome, ...}; ``outcome`` is one
    of no-config, no-time, control-down, main-down, walk-failed, passed."""
    res: dict = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "url": DRILL_URL}
    st, why = _own_egress_st()
    relay = (st or {}).get("relay_sg") or {}
    if not (relay.get("name") and isinstance(relay.get("port"), int)):
        res.update(outcome="no-config", reason=why or "own_egress 的 state.json 里没有 relay_sg（备用出口的名字与本机口）")
        return res
    if deadline is not None and time.monotonic() + limit_s + 2 * _CTL_TIMEOUT_S > deadline:
        res["outcome"] = "no-time"
        return res
    down_, proxy, now = _read_own_egress(assume_down=True)
    res["own_egress_now"] = now
    if not (down_ and proxy):
        res.update(outcome="control-down", reason=now)
        return res
    if now in _fallbacks(st):
        res["outcome"] = "main-down"
        return res
    res["chose"], res["member"] = proxy, relay["name"]
    socks = f"127.0.0.1:{relay['port']}"
    res["walk"] = dict(_walk(DRILL_URL, socks, limit_s), via=f"socks5h://{socks}")
    if res["walk"].get("status") is None:
        res["outcome"] = "walk-failed"
        return res
    down2, proxy2, now2 = _read_own_egress()
    res["back"] = {"down": down2, "own_egress_now": now2}
    if proxy2 is None:
        res.update(outcome="control-down", reason=now2)
    else:
        res["outcome"] = "main-down" if down2 else "passed"
    return res


def reset() -> None:
    """Forget the reading, the remembered hosts and the proxied transports (tests; a new event loop)."""
    global _reading
    with _lock:
        _reading = None
        _hosts.clear()
    with _proxied_lock:
        _proxied.clear()

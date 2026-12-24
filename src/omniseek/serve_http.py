"""OmniSeek as a shared HTTP MCP service (streamable-http + bearer-token auth).

ONE always-on process (launchd com.omniseek.organ.eye-http) that every agent / window connects to
over the network, instead of each agent session spawning its own stdio-over-ssh server (N
heavy processes, a cold 86-adapter load each). Token-gated, because OmniSeek drives
credentialed + logged-in-browser tools: it must NEVER serve open.

Run:    OMNISEEK_HTTP_PORT=<port> python -m omniseek.serve_http   (env: OMNISEEK_HTTP_HOST; the port has no default)
Token:  <credentials>/omniseek_http.json  ->  {"token": "..."}  (mode 600)
Client: send  Authorization: Bearer <token>  on every request. Unauthed -> 401.
        /healthz is open (liveness only, returns no data).
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import os
import sys

import uvicorn
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from omniseek.core import auth, portal
from omniseek.server import mcp

logger = logging.getLogger("omniseek.serve_http")

# Bind LOOPBACK by default: OmniSeek drives credentialed + logged-in-browser tools, so a stranger's
# fresh deploy must NOT be reachable off-box. A deployer who wants LAN/tailnet access sets
# OMNISEEK_HTTP_HOST=0.0.0.0 explicitly (and owns putting it behind a firewall / reverse proxy).
HOST = os.environ.get("OMNISEEK_HTTP_HOST", "127.0.0.1")
_IS_LOOPBACK = HOST in ("127.0.0.1", "::1", "localhost")


def _port_from_env() -> int:
    # The port comes ONLY from the service's own configuration (the launchd plist, the systemd unit,
    # the container's environment): two installs on one machine (a live one and a rehearsal) must
    # never meet on a port the code picked for them.
    raw = os.environ.get("OMNISEEK_HTTP_PORT", "").strip()
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 0 < port < 65536:
        raise SystemExit("refusing to start: OMNISEEK_HTTP_PORT is not set to a port number "
                         f"({raw!r}); the service configuration (plist / unit / container) sets it")
    return port


PORT = _port_from_env()
_TOKEN_PATH = auth.CREDS_DIR / "omniseek_http.json"


def _load_token() -> str:
    # The bearer secret is the SOLE access boundary to the credentialed eye, so its confidentiality
    # and strength are correctness properties. Fail closed on a weak or leaky credential:
    #   - refuse a token FILE that group/other could read on POSIX (a real local leak);
    #   - refuse a missing / non-string / too-short token (a truthy "x" is not a secret).
    try:
        st = _TOKEN_PATH.stat()
    except OSError as exc:
        raise SystemExit(f"refusing to start: cannot stat token file {_TOKEN_PATH}: {exc}")
    if os.name == "posix" and (st.st_mode & 0o077):
        raise SystemExit(
            f"refusing to start: token file {_TOKEN_PATH} is group/other-accessible "
            f"(mode {oct(st.st_mode & 0o777)}); run: chmod 600 {_TOKEN_PATH}")
    try:
        tok = (json.loads(_TOKEN_PATH.read_bytes()) or {}).get("token")
    except Exception:  # noqa: BLE001
        tok = None
    if not isinstance(tok, str) or len(tok) < 16:
        raise SystemExit(
            f"refusing to start: token at {_TOKEN_PATH} is missing or too weak "
            "(need a string of at least 16 chars).")
    return tok


_TOKEN = _load_token()


class TokenAuth(BaseHTTPMiddleware):
    """Bearer-token gate on every request except the open /healthz liveness ping."""

    async def dispatch(self, request, call_next):
        if request.url.path == "/healthz":
            return JSONResponse({"ok": True})
        # Constant-time compare: a plain != leaks the token byte-by-byte via timing.
        presented = request.headers.get("authorization") or ""
        if not hmac.compare_digest(presented, f"Bearer {_TOKEN}"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)


# MCP streamable-http does DNS-rebinding Host-header validation. It guards a browser the operator
# visits from reaching a loopback service via a rebound DNS name. Keep it ON for the safe loopback
# default; only DISABLE it when the operator explicitly binds non-loopback (LAN/tailnet), where it
# would otherwise 421 those clients and the bearer token is the real auth. So: protection tracks
# the bind, instead of being unconditionally off.
# The protection is an ALLOWLIST: switched on with an empty allowed_hosts it rejects EVERY Host
# header, so each loopback client got "421 Invalid Host header" while /healthz said ok (a stranger's
# first install, 2026-10-10). The SDK's own loopback default names the loopback hosts; we name them
# with THIS port only, so a page served from another local port cannot pass the check.
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402


def _transport_security(host: str, port: int) -> TransportSecuritySettings:
    if host not in ("127.0.0.1", "::1", "localhost"):
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)
    names = ("127.0.0.1", "localhost", "[::1]")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[f"{n}:{port}" for n in names],
        allowed_origins=[f"http://{n}:{port}" for n in names])


mcp.settings.transport_security = _transport_security(HOST, PORT)
if not _IS_LOOPBACK:
    logger.warning(
        "OMNISEEK_HTTP_HOST=%s binds NON-loopback: OmniSeek is reachable off-box. Ensure a "
        "firewall / reverse proxy + keep the bearer token secret (it drives credentialed tools).",
        HOST)

# STATELESS streamable-http: the session was pure liability, so remove the session.
# A stateful transport keeps per-connection state IN THIS PROCESS, so every deploy restart
# invalidates the live agent's session id and the client dies with "Session terminated" for the
# REST of its window (an agent has no reconnect verb; only the human can re-attach). That is the
# eye punishing its own improvement: each fix costs the agent the tool.
# The session bought OmniSeek nothing to begin with. Sessions exist for server-initiated traffic
# (sampling, elicitation, progress notifications, SSE resumability); every eye tool is a pure
# request -> response over PROCESS-global state (registry, caches, guards), and not one takes a
# Context or pushes to the client. So statelessness loses no capability, it only drops the handle
# that was breaking.
# Measured 2026-07-25 (real SDK client, same code, one flag): stateful call after a restart ->
# McpError "Session terminated"; stateless -> succeeds unchanged. Cost of a fresh transport per
# request: median 2.9ms -> 3.1ms on a CPU-only tool, against a ~16s broad search.
# To revert, drop this line (the SDK default is stateful).
mcp.settings.stateless_http = True

app = mcp.streamable_http_app()  # Starlette ASGI app; streamable-http MCP served at /mcp
app.add_middleware(TokenAuth)
# Outermost layer: count requests in flight so the memory guard (eye.memguard) restarts the service
# only at an idle moment. Pure ASGI, so a streamed response counts until its last body chunk.
from omniseek.core.memguard import InflightMiddleware  # noqa: E402
app.add_middleware(InflightMiddleware)

# Graceful shutdown: COMPOSE the ASGI lifespan so a deploy restart (SIGTERM -> graceful uvicorn
# shutdown) DRAINS the background loops instead of SIGKILLing the recall single-writer queue mid-
# flush. app.router.lifespan_context is ALREADY FastMCP's own session lifespan; compose_lifespan
# delegates its startup + shutdown UNCHANGED (an inner `async with`; here _eye_lifespan, FastMCP's
# lifespan plus the portal bind and the background starts) and only adds a FAIL-SAFE
# drain_all() on the shutdown side (any drain error is logged, never fatal). Confirmed shape
# (starlette 1.0.0 / mcp streamable-http): lifespan_context is a callable `app -> async context
# manager` and Starlette copies the yielded state into the lifespan scope, so compose_lifespan
# re-yields FastMCP's state. Must run after `app = ...` and before uvicorn.run (below, in main()).
# The shutdown side is CAPPED (lifecycle.SHUTDOWN_CAP_S_DEFAULT, OMNISEEK_SHUTDOWN_CAP_S): uvicorn awaits
# the lifespan shutdown with no timeout, and a stall there (10-10 15:55, 10-11 12:25) kept the old
# process alive and the new one from starting. Past the cap a watchdog logs who is still running,
# dumps every thread's stack and forces the exit, so launchd can start the next process. The cap is
# armed by _CappedServer below where uvicorn starts the lifespan shutdown (compose_lifespan arms it
# again, idempotently, and records which step is running).
# The wait BEFORE the lifespan shutdown, for open connections and running requests, is capped too
# (lifecycle.DRAIN_CAP_S_DEFAULT, OMNISEEK_DRAIN_CAP_S): main() passes it to uvicorn as
# timeout_graceful_shutdown, and _CappedServer arms a hard watchdog on the same clock from its
# signal handler, so SIGTERM to exit is at most drain cap + shutdown cap + backstop (65 s by default;
# launchd's ExitTimeOut must stay above that, see OmniSeek-drain-cap report).
from omniseek.core import lifecycle  # noqa: E402
_fastmcp_lifespan = app.router.lifespan_context


@contextlib.asynccontextmanager
async def _eye_lifespan(app_):
    """FastMCP's own lifespan, plus OmniSeek's startup: bind the ONE portal (omniseek.core.portal) to this
    loop, the loop every request runs on, so a thread reaches the async core only through it; then
    start the background services that use it. The portal stays bound through the shutdown drain
    (compose_lifespan drains inside this context)."""
    async with _fastmcp_lifespan(app_) as state:
        from omniseek.core import portal
        portal.bind()
        _start_background_services()
        yield state


app.router.lifespan_context = lifecycle.compose_lifespan(_eye_lifespan, cap_s=lifecycle.shutdown_cap_s())

_CappedServer = lifecycle.capped_server_class(uvicorn.Server, cap_s=lifecycle.shutdown_cap_s())


def _start_background_services() -> None:
    """Start the in-service background loops. Called ONCE from the lifespan startup (_eye_lifespan),
    after the portal is bound, because the warmer, the recall ingest and the job scheduler's sensor tick
    reach the async core through omniseek.core.portal.run: started before the bind,
    their first calls would fail (a plain thread with no bound loop raises NoEventLoopError). The
    lifespan startup runs before uvicorn opens the listener, so the
    boot stays fast. Only this HTTP service starts them: a server an app starts over stdio lives as long as
    the app, and starts the index's writer alone (server._do_without_a_service)."""
    # Background cache warmer, tied to THIS always-on service (replaces the standalone launchd
    # cron, which was observed to fire only once — see omniseek.core.prewarm): warm the
    # query-independent slow sources on startup + every 30min so Lever B's caches stay hot.
    # JUDGMENT (prewarm stays its OWN daemon, NOT folded into the jobs scheduler): the warmer is a
    # continuous WARM LOOP with two properties the calendar/interval job model would break — it warms
    # ON ENTRY (kills the cold-herd the instant the service (re)starts, before any tick would fire),
    # and it carries a refresh-margin contextvar that must run on its own thread inline. Folding it
    # into the 900s serial job tick would delay the boot warm and change its 1800s cadence, so it
    # stays a dedicated thread; the jobs scheduler owns the CALENDAR/interval self-maintenance instead.
    # They START here, in the lifespan startup, and S2 drains them on the lifespan shutdown (see the
    # compose_lifespan wiring above).
    import threading
    from omniseek.core import prewarm
    threading.Thread(target=prewarm.warm_loop, name="cache-warmer", daemon=True).start()
    # Perception-memory index (eye.recall): make the enumerable sources STATEFUL. init() is
    # fail-open (a bad index never crashes boot); ENABLE writes for THIS process only (cron
    # processes that hit the same ingest hook leave WRITES_ENABLED False → no cross-process writer);
    # start the single serialized writer + a Path-C completeness ingest loop beside the warmer.
    try:
        from omniseek.core import recall
        from omniseek.core.recall import writer as _recall_writer
        if recall.init():
            _recall_writer.WRITES_ENABLED = True
            # The writer (observations into SQLite) and the embed worker (their vectors, afterwards).
            recall.start_writer()
            threading.Thread(target=recall.ingest_loop, name="recall-ingest", daemon=True).start()
            # Curator phase 2 yield tap: start its single drain daemon beside the recall writer, under
            # the SAME WRITES_ENABLED guard (idempotent). Cron/CLI processes leave WRITES_ENABLED
            # False → no drain thread runs there → no cross-process pollution of the yield statistic.
            from omniseek.core.curator import yield_tap as _yield_tap
            _yield_tap.start_writer()
            logger.debug("curator yield tap: drain thread started")
            # Phase 2 (vector): preload the embedder AND the search matrices, in a background
            # thread, never synchronously. A synchronous warm() here held the listener closed for
            # the whole ~8-9s warmup, so every restart became a 9-second outage and the deploy
            # health gate rejected the release outright (measured 2026-08-22: RUNTIME BUILD ID
            # MISMATCH -> rollback). The thread keeps boot instant; a request that arrives before
            # warmup finishes takes the same lazy, fail-open path it always did, and once warm()
            # completes the first hybrid call drops from ~9s to well under a second. While it runs a
            # search skips the vector arm instead of waiting on the warmup's locks (
            # otherwise the first search after a restart would sit out its whole wait budget); start_warm
            # sets that flag before the thread starts, see recall._WARMING.
            recall.start_warm()
            logger.debug("recall index: writes enabled + ingest loop + embed worker started")
    except Exception as exc:  # noqa: BLE001 — the index is best-effort; never block boot
        logger.warning("recall index disabled (init failed): %s", exc)
    # In-process JOB scheduler (generalizing the sensor scheduler): every scheduled piece of
    # OmniSeek's self-maintenance (the sensor tick + the transplanted watchdogs / curator / audit /
    # digest) runs as a declarative row on ONE daemon loop in the process that writes memory. Start it
    # HERE (the writer process), AFTER writes are enabled above, so its WRITES_ENABLED guard passes; a
    # cron / CLI import never reaches this call site and its guard refuses anyway. Fail-open: a
    # scheduler hiccup must never block boot. (This absorbs the deleted launchd crons + the loop.)
    try:
        from omniseek.core import jobs as _jobs
        if _jobs.start_scheduler() is not None:
            logger.debug("job scheduler started (tick %ds, %d rows)",
                        _jobs.TICK_SECONDS, len(_jobs.registry()))
    except Exception as exc:  # noqa: BLE001 — the scheduler is best-effort; never block boot
        logger.warning("job scheduler not started (%s)", exc)


def _raise_fd_limit(want: int = 16384) -> None:
    """Raise THIS process's soft open-file limit toward `want`. macOS launchd hands a service a 256
    soft NOFILE by default (launchctl limit maxfiles), which a 95-source fan-out under nested
    omniseek_gather blows through with "Too many open files". The process-global egress semaphore in
    fetcher caps concurrent egress below this ceiling; raising the ceiling gives that cap real
    headroom (256 concurrent sockets plus the DB / logs / CDP / listener fds must all fit). Fail-open:
    a platform that refuses the raise keeps the old limit, and egress stays bounded, so the worst
    case is queueing, never a wrong result."""
    if os.name == "nt":
        return   # Windows has no such limit
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = want if hard == resource.RLIM_INFINITY else min(want, hard)
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
            logger.debug("fd limit raised: soft %s to %s (hard %s)", soft, target, hard)
    except Exception as exc:  # noqa: BLE001: never block boot on an rlimit tweak
        logger.warning("fd limit raise skipped (%s)", exc)


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Quiet per-request stateless MCP and low-level HTTP INFO chatter; warnings and errors stay.
    for _noisy in ("mcp.server.lowlevel.server", "mcp.server.streamable_http",
                   "mcp.server.streamable_http_manager", "httpx", "httpcore"):
        logging.getLogger(_noisy).setLevel(logging.WARNING)
    from omniseek.core import _lograte, scratch
    _lograte.install_on_root()  # no single logger may flood the boot log (fresh-install OpenAlex storm)
    scratch.install()  # this process's own temp directory; ended processes' leftovers go (eye.scratch)
    _raise_fd_limit()  # a 95-source fan-out under nested omniseek_gather needs headroom over macOS's 256 default
    from omniseek.core import cache
    pruned = cache.clear_expired()  # TTL only gates reads; sweep dead files each (re)start
    logger.debug("cache: pruned %d expired entries", pruned)
    # Memory ceiling backstop (eye.memguard): past a footprint ceiling, restart the way a deploy does
    # (SIGTERM to self -> graceful drain -> launchd KeepAlive). HTTP service only; fail-open.
    try:
        from omniseek.core import memguard
        memguard.start()
    except Exception as exc:  # noqa: BLE001 -- the guard is best-effort; never block boot
        logger.warning("memguard not started (%s)", exc)
    from omniseek.server import _boot_summary, _senses_report, _warm_heavy_imports
    _warm_heavy_imports()  # same first-import race exists under HTTP; see the helper's docstring
    logger.debug(_senses_report())
    # The one INFO line of a start (stranger report item 8); the lines above are at DEBUG.
    logger.info(_boot_summary(f" (HTTP on {HOST}:{PORT}, token-gated, MCP at /mcp)"))
    # uvicorn.run(app, ...) minus its reload / multi-worker branches (unused here), with two changes:
    # the Server arms the drain cap on SIGTERM and the shutdown cap where uvicorn logs "Waiting for
    # application shutdown." (see lifecycle.cap_lifespan_shutdown for why compose_lifespan's own
    # arming is not enough), and timeout_graceful_shutdown bounds the wait for connections
    # (a uvicorn.Config parameter, read in Server.shutdown; checked in the deployed 0.48.0; 0 here
    # passes None, uvicorn's "wait forever").
    # lifecycle.answer_running_calls_on_exit sets that timeout AND keeps
    # sse_starlette from cutting every SSE stream at the signal, so a call running at a restart gets
    # its answer to the caller within the drain cap instead of the caller reading half a response.
    config = uvicorn.Config(app, host=HOST, port=PORT, log_level="info")
    lifecycle.answer_running_calls_on_exit(config, lifecycle.drain_cap_s())
    server = _CappedServer(config)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(3)   # uvicorn.main.STARTUP_FAILURE, as uvicorn.run does


if __name__ == "__main__":
    main()

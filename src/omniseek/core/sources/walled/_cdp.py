"""Shared CDP (Chrome DevTools Protocol) helper for walled-garden adapters.

Connects to a Chrome that is already running with a debugging port and that a person logged in to
(how: where.LOGIN_GUIDE). zhihu, yipinsanfendi, douban_groups and xianyu share the one on port 9222;
xiaohongshu has its own on 9223. The logins live in that Chrome's own profile folder, so they survive a
restart, and a person logs in once.

## ⚠️ CDP-in-async fix (2026-05-28 phase 7)

FastMCP's `@mcp.tool()` decorator may run sync tool functions in a thread
that has an asyncio event loop attached (from anyio/asyncio internals).
Playwright's `sync_playwright()` refuses to start when an asyncio loop
exists on the current thread, raising:
    "Playwright Sync API inside asyncio loop"

**Fix**: `cdp_call(callback)` runs the entire Playwright session inside
a fresh thread (no asyncio loop) and returns the callback's result.
All CDP adapters should use `cdp_call` instead of `cdp_page`.

`cdp_page` is kept for backward compat (legacy direct-Python invocations)
but emits a deprecation warning when used from an async context.

## Page globals need the page's own world (2026-10-24)

patchright runs `page.evaluate` in an isolated world: the DOM is shared, but
the site's own JavaScript globals (`window.lib`, `window.__INITIAL_STATE__`)
are not there, so a read of one comes back undefined. Read a page global with
`page_world_evaluate`; a DOM read stays on `page.evaluate`. Two older findings
that a site "has no such global" (xiaohongshu, 2026-06-18) came from the
isolated world, so they prove nothing.

## Page listeners run in the context they were registered in (2026-11-07)

The sync browser library calls every `page.on(...)` / `page.once(...)` listener
on a greenlet of its own (one per event), which starts with an empty context:
before this, whatever such a listener noted through `diag` (or read from the
caller's context: cache-only, the deadline, the health-check ledger) was lost.
This module now wraps `on`, `once` and `remove_listener` of the library's sync
objects once, at import (`_listeners_in_registering_context`): `on` / `once`
take `contextvars.copy_context()` at the moment of registration and each call of
the listener runs in a fresh copy of it, the way an asyncio callback runs in the
context captured when it was scheduled. Inside a `cdp_call` / `cdp_render`
callback that is the caller's context, so a note made in a listener reaches the
caller's diagnostic. A copy per call (not the one context every time) because a
listener that calls back into the page (`resp.json()`, `resp.text()`) lets the
next event's greenlet run the same listener before the first call returns, and
one context cannot be entered twice at once; a context variable a listener sets
therefore does not carry over to its next call (mutable values such as the
diagnostic's record list are shared, as in any copy). `remove_listener(event, f)`
takes off what `on(event, f)` put on. Adapters register listeners the
plain way; none wraps its own.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import logging
import os
import pathlib
import queue
import re
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, AsyncContextManager, Callable, Iterator, Optional
from urllib.parse import urlsplit

import anyio

from omniseek.core import _optdep, _probe, backup_route, cache, diag, portal, profile, upstreams
from omniseek import where

logger = logging.getLogger(__name__)

# Prefer patchright — a stealth-patched, API-identical Playwright drop-in that
# removes the Runtime.enable CDP call + console leaks (phase 13 anti-detection
# overhaul, 2026-05-29). Falls back to vanilla playwright if patchright is
# absent: both are pinned at 1.60.0 and the Runtime.enable leak was empirically
# absent on our Chrome 148 even with vanilla, so the fallback is safe (it just
# loses patchright's defense-in-depth, not correctness). A silent fallback would
# strip the whole walled cluster's stealth base with no signal, so warn loudly on
# import AND surface the active engine in cdp_health (see below).
# With neither installed (an install without the [walled] extra) the sources that import this module still
# register, so the catalogue keeps their names and the reason they are off; the first call that needs the
# browser raises with the command that adds the extra.
try:
    from patchright.sync_api import Browser, BrowserContext, Page, sync_playwright
    _CDP_ENGINE = "patchright"
except ImportError:  # pragma: no cover
    try:
        from playwright.sync_api import Browser, BrowserContext, Page, sync_playwright
        _CDP_ENGINE = "playwright"
        logger.debug("patchright unavailable; CDP stealth degraded to vanilla playwright")
    except ImportError:
        Browser = BrowserContext = Page = Any
        _CDP_ENGINE = ""

        def sync_playwright():
            return _optdep.require("patchright.sync_api", "walled").sync_playwright()

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
DEFAULT_THREAD_TIMEOUT = 90  # seconds


# None once the wrapper is installed; otherwise why not (cdp_health's answer carries it, so a library
# that moved its internals shows up there instead of every listener's notes going quietly missing).
_LISTENER_CONTEXT_MISSING: Optional[str] = "not installed yet"


def _listeners_in_registering_context() -> None:
    """Make ``on`` / ``once`` listeners of the library's sync objects run in the context they were
    registered in, and keep ``remove_listener`` working (module docstring). Installed once."""
    global _LISTENER_CONTEXT_MISSING
    if not _CDP_ENGINE:
        _LISTENER_CONTEXT_MISSING = None  # no browser library, so no page can register a listener
        return
    try:
        if _CDP_ENGINE == "patchright":
            from patchright._impl._sync_base import SyncBase
        else:  # pragma: no cover
            from playwright._impl._sync_base import SyncBase
        lib_on, lib_once, lib_remove = SyncBase.on, SyncBase.once, SyncBase.remove_listener
    except (ImportError, AttributeError) as exc:
        _LISTENER_CONTEXT_MISSING = f"{_CDP_ENGINE} internals moved ({type(exc).__name__}: {exc})"
        logger.warning("page listeners will run outside the caller's context, their diag notes are "
                       "lost: %s", _LISTENER_CONTEXT_MISSING)
        return
    if getattr(SyncBase, "_omniseek_listener_context", False):
        _LISTENER_CONTEXT_MISSING = None
        return

    def _wrapped(self, event, f, once: bool):
        ctx = contextvars.copy_context()
        listeners = self.__dict__.setdefault("_omniseek_listeners", {})
        key = (event, f)

        # updated=(): the library keeps its own wrapper as an attribute on the function it is given,
        # and f's attributes must not hand this one the wrapper of an earlier direct registration
        @functools.wraps(f, updated=())
        def run(*args):
            if once and listeners.get(key) is run:
                listeners.pop(key, None)
            return ctx.copy().run(f, *args)

        old = listeners.get(key)
        if old is not None:  # the same f again: the library keeps one listener per function
            try:
                lib_remove(self, event, old)
            except Exception:  # noqa: BLE001 (a once listener that already fired is gone)
                pass
        listeners[key] = run
        return run

    def on(self, event, f):
        return lib_on(self, event, _wrapped(self, event, f, False) if callable(f) else f)

    def once(self, event, f):
        return lib_once(self, event, _wrapped(self, event, f, True) if callable(f) else f)

    def remove_listener(self, event, f):
        run = self.__dict__.get("_omniseek_listeners", {}).pop((event, f), None)
        return lib_remove(self, event, run if run is not None else f)

    SyncBase.on, SyncBase.once, SyncBase.remove_listener = on, once, remove_listener
    SyncBase._omniseek_listener_context = True
    _LISTENER_CONTEXT_MISSING = None


_listeners_in_registering_context()


# ── on-demand browser lifecycle (2026-08-29) ──────────────────────────────────────────────────
# Until now the four CDP Chromes were launched at boot by launchd and stayed up forever, because
# this module only ever CONNECTS (see cdp_page's "Don't close the browser — it's shared,
# persistent"). Measured cost of that choice on the live host: 3.1 GB of resident memory across 64
# processes, 11.5 GB of profile directories, and 248,762 lines of error log from browsers retrying
# an unreachable Google push transport. Measured benefit: about 24 calls a day, each a few seconds.
#
# The memory mattered because the machine has 16 GB of memory and its swap was 98.3% full, which
# pushed the 1.4 GB recall index onto disk and made a cold vector query take 8.8 s out of an 11 s
# search budget — starving several dozen sources into timeout. Freeing the browsers is the only
# lever that returns GBs (measured alternatives: capping local retrieval returns nothing, and the
# unified memory is soldered so it cannot be upgraded).
#
# Three facts make on-demand safe, all measured 2026-08-29 on the mainland xiaohongshu browser (port 9224, deleted since):
#   1. `launchctl kill TERM` does NOT get auto-restarted: KeepAlive is {Crashed, !SuccessfulExit},
#      so a deliberate stop stays stopped while a crash still self-heals.
#   2. Cold start to a usable browser takes 1 second (profile and cache are already on disk).
#   3. The login session survives: after a restart the page returned to xiaohongshu.com/explore,
#      not the login wall, and the Cookies file kept updating.
_CDP_STATE_DIR = where.state() / "cdp-lastuse"

# port → launchd label. A port that is NOT here (e.g. the jailed 9444 render Chromium, which is a
# colima container and not a launchd service) is left completely alone: ensure_browser returns
# immediately and behaviour is byte-identical to before.
_CDP_SERVICES = {
    "9222": where.label("cdp-cn-forums"),
    "9223": where.label("cdp-xhs"),
}

# port → how many connections OmniSeek may hold to that Chrome at once. The ONE place this is decided,
# read by both ways in (the persistent pool, _pool_for, and the per-call path's gate, _gate_for):
#   * 9222, the shared browser (logins: zhihu, 一亩三分地, ...): 3, a few reused connections so
#     concurrent named walled fetches do not queue behind each other (the Chrome's CDP pump
#     serializes commands anyway; page loads and renders still overlap);
#   * 9223, xiaohongshu: 1, strictly one flow at a time (anti-ban: an account that must not
#     look automated).
# A port that is not here (the jailed 9444 render Chromium, a new browser nobody listed) gets 1: one
# at a time is the safe side to be wrong on. tests/test_cdp_ondemand.py fails when a port in
# _CDP_SERVICES has no row here, so a new browser's size is a decision, not a default.
_CDP_MAX_CONNECTIONS = {
    "9222": 3,
    "9223": 1,
}
_CDP_DEFAULT_CONNECTIONS = 1

_PORT_RE = re.compile(r":(\d+)")
_START_LOCK = threading.Lock()
_START_TIMEOUT_S = 20  # cold start measured at 1s; 20 is a generous ceiling, not an expectation


def cdp_port(cdp_url: str) -> Optional[str]:
    m = _PORT_RE.search(cdp_url or "")
    return m.group(1) if m else None


def cdp_service_for(cdp_url: str) -> Optional[str]:
    port = cdp_port(cdp_url)
    return _CDP_SERVICES.get(port) if port else None


def live_port_refusal(cdp_url: str) -> str:
    """Why this process may not start or connect to the browser at ``cdp_url``, or "" when it may.

    The launchd browsers (_CDP_SERVICES) belong to the live eye. A process that is not the live eye
    (where.not_live_reason: another HOME, or the rehearsal switch) gets a reason here and is refused
    before any launchctl call or connection; a port that is no launchd service (the jailed 9444 render
    Chromium) is never refused here. Nor is a browser with a person's logins in it touched before the profile
    allows it (profile.browser_allowed)."""
    label = cdp_service_for(cdp_url)
    if label is None:
        return ""
    why = where.not_live_reason()
    if why:
        return f"CDP browser {label} belongs to the live eye and this process is not the live eye ({why})"
    if not profile.browser_allowed():
        return (f"no browser is used until the user allows it (walled.enabled in {where.show(where.root())}/"
                f"profile.json). How: {where.LOGIN_GUIDE}")
    return ""


def max_connections(cdp_url: str) -> int:
    """How many connections OmniSeek may hold to the Chrome at ``cdp_url`` at once (the port's row of
    _CDP_MAX_CONNECTIONS; 1 for a port with no row or a url without a port)."""
    port = cdp_port(cdp_url)
    return _CDP_MAX_CONNECTIONS.get(port, _CDP_DEFAULT_CONNECTIONS) if port else _CDP_DEFAULT_CONNECTIONS


def touch_last_use(cdp_url: str) -> None:
    """Stamp 'this browser was used just now' on DISK.

    On disk rather than in a module global because the reaper that stops idle browsers runs as a
    process-isolated job (its own interpreter, see jobs._run_isolated_with_budget), so it cannot
    see any in-process counter. A failure to stamp must never break the call that is about to
    happen, hence the swallow: the worst case is the reaper stopping a browser one cycle early,
    which costs a 1 second restart."""
    port = cdp_port(cdp_url)
    if not port:
        return
    try:
        _CDP_STATE_DIR.mkdir(parents=True, exist_ok=True)
        (_CDP_STATE_DIR / port).write_text(str(time.time()), encoding="utf-8")
    except OSError:  # noqa: BLE001 — telemetry, never load-bearing
        pass


def read_last_use(port: str) -> Optional[float]:
    """Epoch seconds of the last recorded use of this port, or None if never recorded."""
    try:
        return float((_CDP_STATE_DIR / port).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def ensure_browser(cdp_url: str) -> None:
    """Make sure the CDP Chrome for this url is running, starting it if it is not.

    No-ops on any non-macOS host and on any port outside _CDP_SERVICES, so the only environment
    whose behaviour changes is the deployment's launchd-managed browsers.

    Raises RuntimeError if the browser cannot be brought up: the caller (cdp_call) already
    propagates exceptions and every walled adapter degrades a raise to an empty result, so a
    failed start surfaces as 'this source returned nothing' plus a logged reason, exactly like a
    dead browser did before this existed.

    A launchd port in a process that is not the live eye (live_port_refusal) raises at once, on every
    platform, before any health probe or kickstart."""
    refusal = live_port_refusal(cdp_url)
    if refusal:
        raise RuntimeError(refusal)
    if sys.platform != "darwin":
        return
    label = cdp_service_for(cdp_url)
    if label is None:
        return
    if cdp_health(cdp_url)[0]:
        touch_last_use(cdp_url)
        return
    with _START_LOCK:
        # Double-check: a concurrent caller may have started it while we waited for the lock.
        if cdp_health(cdp_url)[0]:
            touch_last_use(cdp_url)
            return
        logger.info("CDP browser %s is down; starting on demand", label)
        try:
            subprocess.run(
                ["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"],
                check=False, timeout=10,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"could not launch CDP browser {label}: {exc}") from exc
        deadline = time.time() + _START_TIMEOUT_S
        while time.time() < deadline:
            if cdp_health(cdp_url)[0]:
                touch_last_use(cdp_url)
                logger.info("CDP browser %s ready", label)
                return
            time.sleep(0.3)
    raise RuntimeError(f"CDP browser {label} did not become ready within {_START_TIMEOUT_S}s")


def close_browser(cdp_url: str, timeout: float = 5.0) -> bool:
    """Ask the Chrome at ``cdp_url`` to shut down the normal way, with the CDP command Browser.close.

    Why not a signal (measured 2026-10-05 on the live host, with a throwaway Chrome run exactly like the
    four services): at startup Chrome clones its own app bundle into a temp directory, and only the
    end of a normal shutdown starts the helper that deletes the clone (see omniseek.core.chrome_clones).
    ``launchctl kill TERM`` left the clone behind 12 times out of 12 (no cleanup helper ever
    started), and still 10 of 10 with AbandonProcessGroup set; after Browser.close the helper ran
    and the clone was gone with the browser 13 times out of 13 (3 of them through the reaper's own
    stop path). Returns True when Chrome took the command (its reply arrived, or it dropped the
    connection while closing); False when nothing answers on the port or the command could not be
    sent. Standard library only: one WebSocket handshake and one text frame."""
    import base64
    import json
    import socket

    ws_url = _browser_instance(cdp_url)
    if not ws_url:
        return False
    parts = urlsplit(ws_url)
    if parts.scheme != "ws" or not parts.hostname or not parts.port:
        return False
    payload = json.dumps({"id": 1, "method": "Browser.close"}).encode()
    mask = os.urandom(4)
    frame = (bytes([0x81, 0x80 | len(payload)]) + mask
             + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))
    try:
        with socket.create_connection((parts.hostname, parts.port), timeout=timeout) as s:
            key = base64.b64encode(os.urandom(16)).decode()
            s.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: {parts.hostname}:{parts.port}\r\n"
                       "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                       f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    return False
                head += chunk
            status = head.split(b"\r\n", 1)[0].split(b" ")
            if len(status) < 2 or status[1] != b"101":
                logger.info("Browser.close on %s: handshake refused (%r)", cdp_url, head[:80])
                return False
            s.sendall(frame)
            try:
                s.recv(4096)   # the reply, or b"" when Chrome closes the socket first
            except OSError:
                pass
        return True
    except OSError as exc:
        logger.info("Browser.close on %s failed: %s", cdp_url, exc)
        return False


# Live cdp_call count. Each worker holds exactly one tab, and active tabs are always the
# most-recently-opened, so the tab-sweep keeps the newest ``in-flight + margin`` tabs — that
# way it can NEVER reap a tab an in-flight call is using, even under dozens of concurrent
# name-called walled fetches, while still reaping tabs LEAKED by prior timed-out workers (a
# leaked-but-still-blocked worker stays counted until it truly dies, then its stale tab ages
# out). A timed-out worker is a daemon → still running (still counted) until its blocked op
# returns, so its tab is protected exactly while the worker lives, reaped once it's gone.
_inflight_cdp = 0
_inflight_lock = threading.Lock()


# Per-Chrome gate on the per-call path. The default cdp_call path spawns a fresh thread PER call, so
# without a bound two named walled fetches to the SAME Chrome run truly concurrently: two tabs, two
# same-site searches on one shared browser → the site's flood-control throttles one and OmniSeek
# SILENTLY caches the empty as success (the gap-③ false-empty; proven 2026-06-22: two parallel
# 一亩三分地 fetches false-emptied one, while a serial fetch returned 35). The gate admits at most the
# port's row of _CDP_MAX_CONNECTIONS (the same table the pool reads, so both paths hold the same
# number of connections). Sites that must not see two flows at once keep their own serialization on top
# (yipinsanfendi's _run chokepoint). Keyed by cdp_url so different Chromes never block each other.
_cdp_gates: dict[str, "threading.Semaphore"] = {}
_cdp_gates_lock = threading.Lock()


def _gate_for(cdp_url: str) -> "threading.Semaphore":
    g = _cdp_gates.get(cdp_url)
    if g is None:
        with _cdp_gates_lock:
            g = _cdp_gates.get(cdp_url)
            if g is None:
                g = threading.Semaphore(max_connections(cdp_url))
                _cdp_gates[cdp_url] = g
    return g


def _sweep_excess_tabs(ctx, keep_recent: int = 6) -> None:
    """Close the OLDEST excess tabs that prior timed-out calls leaked — WITHOUT ever reaping a
    tab an in-flight call is actively using.

    When ``cdp_call`` hits its thread join-timeout it abandons the worker, whose tab stays
    open until its blocked Playwright op finally times out (usually seconds — but pathological
    timing can let tabs accumulate in the shared Chrome → memory bloat → the 'silent death'
    the watchdog otherwise has to relaunch). We keep the newest ``max(keep_recent, in-flight+2)``
    tabs: active tabs are always the most-recent, so this protects EVERY concurrent live call
    and still reaps clear leaks. (The old fixed keep_recent=6 closed the oldest-beyond-6 by
    creation order even when >6 calls ran at once → it could close an in-flight tab →
    TargetClosedError → 3 consecutive CDP errors → a FALSE 6h backoff on a servable source;
    'dozens of parallel walled' would have made that the norm.)

    Only where the browser is the deployment's own (a parts table). On an ordinary install it is the user's,
    and the old tabs in it are theirs: every call closes its own, and nothing else is closed there."""
    if not where.has_table():
        return
    try:
        pages = ctx.pages
    except Exception:  # noqa: BLE001
        return
    with _inflight_lock:
        active = _inflight_cdp
    keep = max(keep_recent, active + 2)  # +2: tabs created in the window between count and sweep
    if len(pages) <= keep:
        return
    for p in pages[:len(pages) - keep]:  # ctx.pages is creation order → oldest first
        try:
            p.close()
        except Exception:  # noqa: BLE001
            pass


# ── Lever A: persistent CDP connection pool (opt-in via OMNISEEK_CDP_POOL=1) ──────────────────
# The default cdp_call() spawns a fresh thread + sync_playwright() + connect_over_cdp() PER call
# (~1.5-3s of pure driver-startup + CDP-handshake waste, since the browser itself is persistent
# but the connection is rebuilt every time). This pool keeps N persistent worker threads per
# Chrome, each holding ONE long-lived sync_playwright + connection for the process lifetime, and
# runs each callback on a fresh page inside its owning worker thread — which satisfies Playwright
# sync's thread-affinity (a connection is only ever touched by the one thread that created it).
# Its size per Chrome is the port's row of _CDP_MAX_CONNECTIONS (9222, shared: 3;
# 9223: 1, strictly serial, the pool never widens them; any other port: 1).
# Self-heals after a Chrome restart (the reaper stopped it and ensure_browser started a new one, or
# launchd restarted it): before reusing its connection a worker checks that the
# Chrome on the port is still the one it connected to (_browser_instance) and reconnects if not, so
# the first task after a restart already runs on the new browser; only a task in flight at the
# moment Chrome dies fails. The
# flag defaults OFF → behavior is byte-identical to before unless explicitly enabled, so it ships
# inert and is reversible by unsetting the env var.
_POOL_ENV = "OMNISEEK_CDP_POOL"


def _pool_enabled() -> bool:
    return os.environ.get(_POOL_ENV) == "1"


_pools: dict[str, "_CdpPool"] = {}
_pools_lock = threading.Lock()


def _pool_for(cdp_url: str) -> "_CdpPool":
    p = _pools.get(cdp_url)
    if p is None:
        with _pools_lock:
            p = _pools.get(cdp_url)
            if p is None:
                p = _CdpPool(cdp_url, max_connections(cdp_url))
                _pools[cdp_url] = p
    return p


def _browser_instance(cdp_url: str) -> Optional[str]:
    """Which Chrome process is serving this CDP url right now, or None if nothing answers.

    Chrome mints a new browser id at every launch and publishes it as /json/version's
    webSocketDebuggerUrl, so two reads compare equal only while the same process is up. This is the
    pool's reuse test. Browser.is_connected() cannot be: Playwright's sync API updates that flag
    only while a call is running on the connection's thread, so a worker parked in q.get() keeps
    reading True for a Chrome that exited while it waited, and its next task would fail with
    TargetClosedError before the one after it reconnected."""
    import httpx

    try:
        resp = httpx.get(f"{cdp_url}/json/version", timeout=3)
        if resp.status_code == 200:
            return resp.json().get("webSocketDebuggerUrl") or None
    except Exception:  # noqa: BLE001: no answer means there is no browser to match
        pass
    return None


def _no_browser(cdp_url: str) -> str:
    return f"no browser listens on {urlsplit(cdp_url).netloc}; how to start one and log in there: {where.LOGIN_GUIDE}"


def _connect_browser(pw, cdp_url: str) -> Browser:
    """The running Chrome at ``cdp_url``. The library's own error for a port where nothing listens is of a class
    named just ``Error``, and that word was all a caller got to read."""
    try:
        return pw.chromium.connect_over_cdp(cdp_url, timeout=10000)
    except Exception as exc:
        if "ECONNREFUSED" in str(exc):
            raise RuntimeError(_no_browser(cdp_url)) from exc
        raise


def _drive(caller_ctx: contextvars.Context, callback: Callable[[Page], Any], page: Page) -> Any:
    """The callback's answer. A failure takes along which page it was looking at (``_note_failure`` says it):
    from a timeout alone, a login page and a bot check look the same as a slow site."""
    try:
        return caller_ctx.run(callback, page)
    except Exception as exc:
        said = ""
        for read in (page.locator("title").first.text_content, page.locator("body").inner_text):
            try:   # a site that refuses may answer with bare JSON, which has no title
                said = said or " ".join((read(timeout=1500) or "").split())[:80]
            except Exception:  # noqa: BLE001 (no such element, or a closed or frozen tab)
                pass
        at = urlsplit(page.url)
        exc.page_shown = f"{said!r} at {at.netloc}{at.path}"
        raise


def _note_failure(url: Optional[str], exc: BaseException) -> None:
    """The diagnostic of a failed call. A host gate that did not admit the render when its turn came
    (``on_turn`` raised; the turn was given up at once) reads as what it is, and an error of the
    browser library's own says which page it met (a flow's own RuntimeError already has its words)."""
    shown = getattr(exc, "page_shown", "")
    if isinstance(exc, upstreams.UpstreamBusy):
        diag.note("cdp_call", url=url, body=f"declared upstream gate, request not sent: {exc}")
    elif shown and not isinstance(exc, RuntimeError):
        said = (str(exc).splitlines() or [type(exc).__name__])[0].rstrip(".")
        diag.note("cdp_call", url=url, exc=RuntimeError(f"{said}; the page shown was {shown}"))
    else:
        diag.note("cdp_call", url=url, exc=exc)


# ── what the page's own requests got, for a running health check (2026-10-04) ──────────────────
# A health check whose page load or in-page fetch got HTTP 429 has not verified anything (see
# omniseek.core._probe): the site answered, but the answer says nothing about whether the path serves.
# The browser's answers never reached OmniSeek, so such a check could only say "down". Now, while a
# health check's ledger is open in the calling thread (and only then), the page cdp_call opens gets one
# listener for its responses: the status of every MAIN-FRAME DOCUMENT (the navigation to initial_url
# and any the callback makes) and every 429 of a FETCH / XHR (an in-page fetch such as douban's rexxar
# call; other fetch / XHR answers are the site's own background traffic, not the check's). Back in the
# calling thread they go into the ledger, so a 429 reads "not verified". Only a listener is added:
# nothing about the navigation, the waits, the concurrency, the connections or the logins changes, and
# no request is added. Outside a health check nothing is attached at all.
#
# One thing a health check gets back differs: when the page's LAST main-frame document answered 429,
# cdp_call raises RateLimitedPage instead of handing back what the callback read off the error page.
# A check that only reads the page (its URL, its title, its HTML) would otherwise call a 429 page
# working (zhihu read the URL, ml_conferences / mpnp_draws the HTML), and True is never re-read.
_watched: dict[int, list] = {}
_watched_lock = threading.Lock()


class RateLimitedPage(RuntimeError):
    """A health check's page: its main document answered HTTP 429 (the message is ``_probe``'s
    wording). Raised by cdp_call only while a health check's ledger is open."""


def _watch(page, seen: Optional[list]) -> None:
    """Attach the response listener to a fresh page (a no-op when ``seen`` is None: no health check)."""
    if seen is None:
        return
    try:
        main = page.main_frame

        def on_response(resp) -> None:
            try:
                kind, status = resp.request.resource_type, resp.status
                if kind == "document":
                    if resp.frame != main:
                        return
                elif kind not in ("fetch", "xhr") or status != 429:
                    return
                seen.append((status, resp.url, upstreams.parse_retry_after(resp.headers), kind == "document"))
            except Exception:  # noqa: BLE001 (recording must never break a page)
                pass
        page.on("response", on_response)
        with _watched_lock:
            _watched[id(page)] = seen
    except Exception:  # noqa: BLE001
        pass


def _unwatch(page) -> None:
    with _watched_lock:
        _watched.pop(id(page), None)


def _record_seen(seen: Optional[list]) -> None:
    """Into the calling thread's health-check ledger (``_probe``) with what the page's requests got."""
    for status, url, retry_after, _doc in list(seen or ()):
        _probe.note_response(status, where=urlsplit(url).hostname or url, retry_after=retry_after)


def _refuse_rate_limited_page(seen: Optional[list]) -> None:
    """Raise RateLimitedPage when the page's last main-frame document answered 429 (see above)."""
    docs = [row for row in list(seen or ()) if row[3]]
    if docs and docs[-1][0] == 429:
        _status, url, retry_after, _doc = docs[-1]
        raise RateLimitedPage(_probe.rate_limited(urlsplit(url).hostname or url, retry_after))


class _Turn:
    """The host's declared gates of ONE render (``acdp_call``'s ``on_turn``), taken on the event loop
    once the render HAS its turn at the Chrome, and held until the page work ends.

    The thread that has the turn cannot take them itself. A pool worker is a Playwright sync thread:
    once ``sync_playwright()`` has started there, ``asyncio.get_running_loop()`` on that thread answers
    with Playwright's own loop, so a sync gate entry (``upstreams.egress``, two ``portal.call``) refuses
    with "portal.run called from a thread running an event loop" and the render is lost (11-12:
    every render row and ml_conferences came back empty from 11-11 on). So that thread only
    asks (``ask``: a ``call_soon_threadsafe`` onto the caller's loop, then a wait on a plain queue),
    and the caller's task on the loop enters the gates and answers (``answer``)."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.asked = anyio.Event()     # set on the loop when the thread with the turn asks
        self.done = anyio.Event()      # set on the loop when the page work has ended (or was given up)
        self._answer: "queue.Queue" = queue.Queue(maxsize=1)
        self._answered = False         # read and written on the loop only

    def ask(self, wait_s: float) -> Optional[BaseException]:
        """On the thread that has the Chrome turn: ask for the gates and wait for the answer. None: go,
        the gates are held. An exception: do not load the page, report it (a gate refused, the caller
        gave up, or no answer within ``wait_s``)."""
        try:
            self._loop.call_soon_threadsafe(self.asked.set)
        except RuntimeError as exc:   # the caller's loop has closed
            return exc
        try:
            return self._answer.get(timeout=wait_s)
        except queue.Empty:
            return TimeoutError(f"CDP turn: no answer from the host's gates within {wait_s:.0f}s; not rendered")

    def answer(self, refusal: Optional[BaseException]) -> None:
        """On the loop: the one answer (None: go); later ones are ignored."""
        if not self._answered:
            self._answered = True
            self._answer.put(refusal)


_CDP_WORKER_STOP = object()
# Idle lifetime (seconds) for a CDP pool worker's patchright driver subprocess:
# if a worker sits idle longer than this (or is retired via _recover), stop its
# patchright driver so node run-driver subprocesses never leak across recoveries
# or idle periods; the next call starts a fresh driver lazily.
_CDP_WORKER_IDLE_S = 600.0


def _stop_playwright(pw: Any) -> None:
    """Stop a sync_playwright instance and terminate its node driver subprocess if
    ``pw.stop()`` fails or hangs on a wedged CDP socket."""
    if pw is None:
        return
    proc = None
    try:
        proc = getattr(getattr(getattr(pw, "_impl_obj", None), "_connection", None), "_transport", None)
        proc = getattr(proc, "_proc", None)
    except Exception:  # noqa: BLE001
        proc = None
    try:
        pw.stop()
    except Exception:  # noqa: BLE001
        pass
    if proc is not None:
        try:
            pid = getattr(proc, "pid", None)
            if pid and getattr(proc, "returncode", None) is None:
                os.kill(pid, 15)
        except OSError:
            pass


class _CdpPool:
    """A pool of persistent worker threads for ONE Chrome (see block comment)."""

    def __init__(self, cdp_url: str, size: int) -> None:
        self.cdp_url = cdp_url
        self.size = size
        self._lock = threading.Lock()
        self._q: "queue.Queue" = queue.Queue()
        self._start_workers()

    def _start_workers(self) -> None:
        """Spawn `size` fresh worker threads bound to the CURRENT queue (at init, and again on
        recovery). A fresh worker makes a fresh sync_playwright + connect on its first task."""
        q = self._q
        for i in range(self.size):
            threading.Thread(target=self._worker, args=(q,),
                             name=f"cdp-pool-{self.cdp_url}-{i}", daemon=True).start()

    def submit(self, callback: Callable, initial_url: Optional[str], timeout: int,
               queue_until: Optional[float] = None, seen: Optional[list] = None,
               turn: Optional[_Turn] = None) -> Any:
        with self._lock:
            q = self._q  # snapshot: a concurrent _recover swap must not split put/get across queues
        reply: "queue.Queue" = queue.Queue(maxsize=1)
        # the caller's context rides with the task: the callback runs in it (see cdp_call)
        q.put((callback, contextvars.copy_context(), initial_url, reply, queue_until, turn, timeout, seen))
        try:
            status, payload = reply.get(timeout=timeout)
        except queue.Empty:
            # The worker did not answer in time. On a serial (size-1) pool this usually means it
            # WEDGED mid-op on a half-dead persistent connection: the socket still reports connected,
            # but the CDP command pump stalled, so a no-timeout new_page()/contexts hangs forever. It
            # cannot recover itself (it never returns to the loop top where is_connected() is checked),
            # and every later submit would queue behind it, so the whole source jams until eye-http
            # restarts. Retire the wedged worker + start a fresh one so the NEXT call reconnects.
            self._recover(q)
            to = TimeoutError(f"CDP call exceeded {timeout}s (pool {self.cdp_url})")
            diag.note("cdp_call", url=initial_url, exc=to)
            raise to
        if status == "err":
            _note_failure(initial_url, payload)
            raise payload
        return payload

    def _recover(self, stale_q: "queue.Queue") -> None:
        """A submit timed out: swap in a FRESH queue + fresh workers, once per wedge, and send
        a stop sentinel to every retired worker on ``stale_q`` so once it unwedges (or if it was
        idle) it stops its patchright driver subprocess and exits instead of leaking node drivers
        forever. Size is unchanged, so the serial anti-ban invariant holds."""
        with self._lock:
            if self._q is not stale_q:
                return  # another timeout already recovered this pool
            self._q = queue.Queue()
            self._start_workers()
        for _ in range(self.size):
            stale_q.put(_CDP_WORKER_STOP)

    def _worker(self, q: "queue.Queue") -> None:
        global _inflight_cdp
        pw = None
        browser: Optional[Browser] = None
        instance: Optional[str] = None  # the Chrome `browser` was connected to (_browser_instance)

        def _connect() -> None:
            nonlocal pw, browser, instance
            # Drop the old handle first: if connecting fails below, the next task must reconnect
            # instead of reusing it (after pw.stop() its is_connected() can still read True).
            browser = None
            # Read the id BEFORE connecting: if Chrome is replaced in between, the id kept is the
            # older one, so the next task sees a mismatch and reconnects once more (harmless). The
            # other order could pair a connection to the dead browser with the new id.
            instance = _browser_instance(self.cdp_url)
            pw = sync_playwright().start()
            browser = _connect_browser(pw, self.cdp_url)

        try:
            while True:
                try:
                    item = q.get(timeout=_CDP_WORKER_IDLE_S if pw is not None else None)
                except queue.Empty:
                    # Release idle patchright driver subprocess; reconnect lazily on the next task.
                    _stop_playwright(pw)
                    pw = None
                    browser = None
                    instance = None
                    continue
                if item is _CDP_WORKER_STOP:
                    return
                callback, caller_ctx, initial_url, reply, queue_until, turn, timeout, seen = item
                if queue_until is not None and time.monotonic() > queue_until:
                    # Its turn came after the caller's budget ran out: do not load the page at all.
                    reply.put(("err", TimeoutError("CDP queue: the caller's time ran out before its turn; "
                                                   "not rendered")))
                    continue
                try:
                    # (Re)connect if this is the first task, the connection is known dead, or the Chrome
                    # on the port is no longer the one we connected to (restarted since the last task).
                    # The last test is the one a restart needs: is_connected() still reads True here.
                    if (browser is None or not browser.is_connected()
                            or _browser_instance(self.cdp_url) != instance):
                        _stop_playwright(pw)
                        pw = None
                        _connect()
                    contexts = browser.contexts
                    if not contexts:
                        raise RuntimeError("No browser context in CDP Chrome — freshly launched + empty?")
                    ctx = contexts[0]
                    with _inflight_lock:
                        _inflight_cdp += 1
                    try:
                        _sweep_excess_tabs(ctx)
                        page = ctx.new_page()
                        _watch(page, seen)   # a health check's ledger only (see _watch)
                        try:
                            # the host's gates only now, for the page load itself, tried
                            # once: refused, this worker drops the task and takes the next;
                            # leased, so a load stuck here gives the host back in time. Taken
                            # by the caller on the loop (_Turn), never on this Playwright thread.
                            refused = turn.ask(timeout) if turn is not None else None
                            if refused is not None:
                                reply.put(("err", refused))
                            else:
                                if initial_url:
                                    _goto_initial(page, initial_url)
                                reply.put(("ok", _drive(caller_ctx, callback, page)))
                        finally:
                            _unwatch(page)
                            try:
                                page.close()
                            except Exception:  # noqa: BLE001
                                pass
                    finally:
                        with _inflight_lock:
                            _inflight_cdp -= 1
                except Exception as exc:  # noqa: BLE001 — report to the caller, keep the worker alive
                    reply.put(("err", exc))
                    try:  # if the connection died, drop it so the NEXT task reconnects
                        if browser is None or not browser.is_connected():
                            browser = None
                    except Exception:  # noqa: BLE001
                        browser = None
        finally:
            _stop_playwright(pw)
            pw = None
            browser = None
            instance = None


def cdp_call(callback: Callable[[Page], Any], *,
             initial_url: Optional[str] = None,
             timeout: int = DEFAULT_THREAD_TIMEOUT,
             cdp_url: str = DEFAULT_CDP_URL,
             queue_until: Optional[float] = None) -> Any:
    """Run a CDP-driven callback in a fresh thread (no asyncio loop).

    Use this from any adapter `search` / `fetch_url` / `health_check`
    method. The callback receives a fresh Page (already at `initial_url`
    if provided) and should return the desired result (HTML string, dict,
    etc.). Exceptions in the callback are propagated to the caller.

    Threading isolation: each call spawns a new daemon thread that opens
    sync_playwright, connects to CDP, opens a tab, runs the callback,
    closes the tab, and tears down playwright. This avoids the
    "Sync API inside asyncio loop" error that would otherwise occur when
    called from FastMCP's async tool dispatch.

    The callback runs in a copy of the CALLER's context (contextvars.copy_context, the way
    asyncio.to_thread hands work to a thread), on the pooled and the per-call path alike: what the
    caller armed (diag capture and tap, cache-only, deadline, probe ledger) holds inside the flow, so
    a diag.note made there reaches the caller's diagnostic. A worker thread started with an empty
    context would drop every such note. A page.on(...) / page.once(...)
    listener the callback registers runs in a copy of the context it was registered in (module
    docstring), so a note made in a listener reaches the caller's diagnostic too.

    The callback runs on a Playwright sync thread, where ``asyncio.get_running_loop()`` answers with
    Playwright's own loop: it must not call a sync entry of OmniSeek (``http.get``, ``cache.get_once``,
    ``upstreams.egress``, anything through ``portal``), which refuses there. A render that must hold a
    host's declared gates uses ``acdp_call(on_turn=...)``, which takes them on the event loop.

    Args:
        callback: function `(page) -> Any`. Runs inside the worker thread, in the caller's context.
        initial_url: optional URL to `page.goto(...)` before invoking callback.
        timeout: max seconds for the entire operation (default 90).
        queue_until: optional monotonic time: the latest this call may wait for its turn at this
            Chrome (the caller's budget); past it, TimeoutError and nothing is loaded.

    Returns:
        Whatever the callback returns.

    Raises:
        TimeoutError: if the operation exceeds timeout.
        CacheOnlyMiss: in cache-only mode (cache_only=True): a cache miss must not drive the browser.
        Any exception raised by the callback or Playwright setup.
    """
    return _cdp_call(callback, initial_url, timeout, cdp_url, queue_until, None)


async def acdp_call(callback: Callable[[Page], Any], *,
                    initial_url: Optional[str] = None,
                    timeout: int = DEFAULT_THREAD_TIMEOUT,
                    cdp_url: str = DEFAULT_CDP_URL,
                    queue_until: Optional[float] = None,
                    on_turn: Optional[Callable[[], AsyncContextManager]] = None) -> Any:
    """``cdp_call`` from the event loop. The browser work blocks, so it runs on a worker thread of the
    IO lane (``portal.IO_LANE``: it waits on the Chrome), with the caller's context.

    ``on_turn``: an async context-manager factory (``upstreams.abrowser_turn``) entered HERE, on the
    loop, only once the call HAS its turn at the Chrome, around the page load and the callback, and
    left when they end (the host's declared gates: a render must not hold a host gate while it queues
    behind other browser calls). When it refuses (``UpstreamBusy``) the turn is given up at
    once and nothing is loaded; that exception is raised here. The thread that has the turn only asks
    for it (``_Turn``): it is a Playwright sync thread, where a sync gate entry refuses."""
    run = functools.partial(_cdp_call, callback, initial_url, timeout, cdp_url, queue_until)
    if on_turn is None:
        return await anyio.to_thread.run_sync(run, None, limiter=portal.IO_LANE, abandon_on_cancel=True)
    turn = _Turn()

    async def _gates() -> None:
        await turn.asked.wait()
        if turn.done.is_set():
            return
        try:
            async with on_turn():
                turn.answer(None)
                await turn.done.wait()
        except Exception as exc:  # noqa: BLE001: a refusal is the render's answer, raised by the thread's side
            if turn._answered:
                logger.warning("CDP render %s: letting go of the host's gates failed: %s", initial_url, exc)
            turn.answer(exc)

    value: Any = None
    err: Optional[BaseException] = None
    async with anyio.create_task_group() as tg:
        tg.start_soon(_gates)
        try:
            value = await anyio.to_thread.run_sync(run, turn, limiter=portal.IO_LANE, abandon_on_cancel=True)
        except Exception as exc:  # noqa: BLE001: re-raised below, once the gates are let go
            err = exc
        finally:
            turn.answer(TimeoutError("CDP render: the caller stopped waiting before its turn; not rendered"))
            turn.done.set()
            turn.asked.set()
    if err is not None:
        raise err
    return value


def _cdp_call(callback: Callable[[Page], Any], initial_url: Optional[str], timeout: int, cdp_url: str,
              queue_until: Optional[float], turn: Optional[_Turn]) -> Any:
    """``cdp_call`` itself; ``turn`` (``acdp_call``'s) is asked for once the call has its Chrome turn."""
    if cache.cache_only():
        # cache-only mode (cache_only=True): never drive the browser on a miss. Checked in the
        # CALLING thread (where fetcher set the flag), before the pool/worker thread is touched. Every
        # caller already degrades an exception to [], so a poll costs the accounts nothing.
        raise cache.not_kept(initial_url)
    # On-demand lifecycle: bring the browser up if the idle reaper stopped it (1s cold start,
    # measured). Deliberately AFTER the cache-only gate — a cache-only poll must not start a
    # browser — and BEFORE the pool branch, so both the pooled and per-call paths are covered.
    ensure_browser(cdp_url)
    # what the page's requests got, kept only while a health check's ledger is open (see _watch)
    seen: Optional[list] = [] if _probe.active() else None
    if _pool_enabled():  # Lever A: route to the persistent connection pool (else per-call below)
        try:
            value = _pool_for(cdp_url).submit(callback, initial_url, timeout, queue_until, seen, turn)
        finally:
            _record_seen(seen)
        _refuse_rate_limited_page(seen)
        return value

    result_queue: queue.Queue = queue.Queue(maxsize=1)
    caller_ctx = contextvars.copy_context()  # the callback runs in it (see the docstring)

    def worker() -> None:
        global _inflight_cdp
        with _inflight_lock:
            _inflight_cdp += 1  # counted BEFORE the tab exists, so a concurrent sweep keeps room for it
        try:
            with sync_playwright() as pw:
                browser = _connect_browser(pw, cdp_url)
                contexts = browser.contexts
                if not contexts:
                    raise RuntimeError("No browser context in CDP Chrome — is it freshly launched and empty?")
                ctx: BrowserContext = contexts[0]
                _sweep_excess_tabs(ctx)  # reap tabs leaked by prior timed-out calls (never active ones)
                page = ctx.new_page()
                _watch(page, seen)   # a health check's ledger only (see _watch)
                try:
                    if initial_url:
                        _goto_initial(page, initial_url)
                    result_queue.put(("ok", _drive(caller_ctx, callback, page)))
                finally:
                    _unwatch(page)
                    try:
                        page.close()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            result_queue.put(("err", exc))
        finally:
            with _inflight_lock:
                _inflight_cdp -= 1

    # Serialize concurrent calls to the SAME Chrome (see _gate_for): hold the gate across the
    # worker's run so two named walled fetches to one browser QUEUE instead of contending (the
    # gap-③ false-empty). Released on the timeout raise too → one stuck call can't block every
    # walled fetch forever (its leaked tab is reaped by _sweep_excess_tabs on the next call).
    gate = _gate_for(cdp_url)
    if queue_until is None:
        gate.acquire()
    else:
        left = queue_until - time.monotonic()
        if left <= 0 or not gate.acquire(timeout=left):
            to = TimeoutError("CDP queue: no turn at this Chrome within the caller's budget; not rendered")
            diag.note("cdp_call", url=initial_url, exc=to)
            raise to
    try:
        # with the Chrome turn, the host's gates tried once (``turn``, taken by acdp_call on the
        # loop); when they refuse, the finally below gives the Chrome turn up at once and nothing is
        # loaded
        refused = turn.ask(timeout) if turn is not None else None
        if refused is not None:
            _note_failure(initial_url, refused)
            raise refused
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            to = TimeoutError(f"CDP call exceeded {timeout}s")
            diag.note("cdp_call", url=initial_url, exc=to)
            raise to
        status, payload = result_queue.get_nowait()
    finally:
        gate.release()
        _record_seen(seen)
    if status == "err":
        # The CDP egress failed (TargetClosedError, a goto timeout, a dead CDP connection, a
        # selector raise inside the callback). Surface it so the fixing agent sees the wall.
        _note_failure(initial_url, payload)
        raise payload
    _refuse_rate_limited_page(seen)
    return payload


def cdp_render(callback: Callable[[Page], Any], *,
               initial_url: str,
               timeout: int = DEFAULT_THREAD_TIMEOUT,
               cdp_url: str = DEFAULT_CDP_URL,
               wait_cloudflare: bool = True) -> Any:
    """Render an ATTACKER-INFLUENCEABLE url in a FRESH, EPHEMERAL incognito context, then run
    ``callback(page)`` on the settled page. The wall-aware probe lane.

    Unlike ``cdp_call`` (which reuses the persistent logged-in DEFAULT context of the credentialed
    cluster), this opens a NEW context per call and tears it DOWN after, so a hostile candidate page
    leaves no cookie / localStorage bleed into the next probe (the red-team's per-probe ephemerality).
    It targets the JAILED Chromium (a network-isolated colima container whose only egress is the
    SSRF-pin proxy, reached via the socat CDP bridge, e.g. cdp_url=http://127.0.0.1:9444), NEVER the
    credentialed cluster. Same fresh-thread pattern as cdp_call (no asyncio loop on the worker
    thread) + the per-cdp_url serialization gate; honors cache.cache_only(). Returns the callback's
    result; raises TimeoutError / the CDP exception on failure (the caller degrades to a blocked
    fetch)."""
    if cache.cache_only():
        raise cache.not_kept(initial_url)
    refusal = live_port_refusal(cdp_url)
    if refusal:
        exc = RuntimeError(refusal)
        diag.note("cdp_render", url=initial_url, exc=exc)
        raise exc

    result_queue: queue.Queue = queue.Queue(maxsize=1)
    caller_ctx = contextvars.copy_context()  # the callback runs in it, as in cdp_call

    def worker() -> None:
        global _inflight_cdp
        with _inflight_lock:
            _inflight_cdp += 1
        try:
            with sync_playwright() as pw:
                browser = _connect_browser(pw, cdp_url)
                ctx: BrowserContext = browser.new_context()  # FRESH incognito; torn down below
                try:
                    page = ctx.new_page()
                    _goto_initial(page, initial_url)
                    if wait_cloudflare:
                        wait_through_cloudflare(page)
                    result_queue.put(("ok", caller_ctx.run(callback, page)))
                finally:
                    try:
                        ctx.close()  # drops the page + ALL cookies/storage for THIS probe
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            result_queue.put(("err", exc))
        finally:
            with _inflight_lock:
                _inflight_cdp -= 1

    with _gate_for(cdp_url):
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            to = TimeoutError(f"CDP render exceeded {timeout}s")
            diag.note("cdp_render", url=initial_url, exc=to)
            raise to
        status, payload = result_queue.get_nowait()
    if status == "err":
        diag.note("cdp_render", url=initial_url, exc=payload)
        raise payload
    return payload


@contextmanager
def cdp_page(initial_url: Optional[str] = None) -> Iterator[Page]:
    """Yield a Playwright Page connected to the persistent Chrome.

    Opens a fresh tab in the existing browser, navigates to `initial_url`
    if provided, and closes the tab when done (leaving other tabs alone).

    Usage:
        with cdp_page("https://www.zhihu.com/search?q=foo") as page:
            page.wait_for_load_state("networkidle")
            html = page.content()
    """
    refusal = live_port_refusal(DEFAULT_CDP_URL)
    if refusal:
        raise RuntimeError(refusal)
    with sync_playwright() as pw:
        try:
            browser = _connect_browser(pw, DEFAULT_CDP_URL)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to connect to CDP at %s: %s", DEFAULT_CDP_URL, exc)
            raise

        # Use the existing default context (which has the user's login state)
        contexts = browser.contexts
        if not contexts:
            raise RuntimeError("No browser context in CDP Chrome — is it freshly launched and empty?")
        ctx: BrowserContext = contexts[0]

        page = ctx.new_page()
        try:
            if initial_url:
                _goto_initial(page, initial_url)
            yield page
        finally:
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass
            # Don't close the browser — it's shared, persistent


def wait_through_cloudflare(page, timeout: float = 20.0) -> bool:
    """Wait out a Cloudflare 'Just a moment' interstitial before reading the page.

    The persistent real Chrome (real profile + fingerprint) solves CF's non-interactive JS
    challenge on its OWN — measured ~2s live (verified 2026-06-11 on 1point3acres). The
    only bug was reading title/content BEFORE it cleared (the cause of the false 'CF-walled,
    needs VNC' verdict). This polls cheaply until the CF markers are gone.

    Returns True once past CF (or never on it); False if it never clears within `timeout` — that
    would be an INTERACTIVE captcha (Turnstile) that genuinely needs a human in VNC, which the
    caller can then report honestly instead of silently returning a challenge page."""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            title = page.title() or ""
            url = page.url or ""
        except Exception:  # noqa: BLE001 — page mid-navigation; retry
            time.sleep(0.6)
            continue
        on_cf = ("Just a moment" in title or "Attention Required" in title
                 or "Checking your browser" in title or "__cf_chl" in url)
        if not on_cf:
            return True
        try:
            page.wait_for_timeout(700)
        except Exception:  # noqa: BLE001
            time.sleep(0.7)
    return False


def cdp_health(cdp_url: str = DEFAULT_CDP_URL, *, ensure: bool = False) -> tuple[bool, str]:
    """Quick connectivity check to the CDP Chrome (defaults to the shared 9222).

    ``ensure`` picks WHICH question is being asked, and the two callers want opposite answers:

    * ``ensure=False`` (default) asks "is this browser running RIGHT NOW". The infra doctor and the
      keepalive need exactly that, and must NOT start anything: a probe that starts browsers would
      fight the reaper, which stops idle ones every 10 minutes by design.
    * ``ensure=True`` asks "would a real call reach this browser", which is what a SOURCE health
      check reports on. ``cdp_call`` starts the browser on demand (~1s), so without this a source
      whose browser is merely idle reads as DOWN: an unobserved state reported as a negative. That
      false verdict is what kept one walled source at a 53-run failure streak while its searches
      worked fine.
    """
    import httpx

    refusal = live_port_refusal(cdp_url)
    if refusal:
        return False, refusal
    if not _CDP_ENGINE:
        return False, f"needs the optional 'walled' dependencies: {_optdep.install_hint('walled')}"
    if ensure:
        try:
            ensure_browser(cdp_url)
        except Exception as exc:  # noqa: BLE001: a failed start IS the health answer, not a crash
            return False, f"browser not running and could not be started: {type(exc).__name__}: {exc}"
    try:
        resp = httpx.get(f"{cdp_url}/json/version", timeout=3)
        if resp.status_code == 200:
            data = resp.json()
            missing = (f"; page listeners lose the caller's context: {_LISTENER_CONTEXT_MISSING}"
                       if _LISTENER_CONTEXT_MISSING else "")
            return True, f"OK ({data.get('Browser', 'Chrome')} via {_CDP_ENGINE}{missing})"
        return False, f"HTTP {resp.status_code}"
    except httpx.ConnectError:
        return False, _no_browser(cdp_url)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


# ── the page's own JavaScript world (2026-10-24) ─────────────────────────────────────────────
def page_world_evaluate(page, script: str, arg: Any = None) -> Any:
    """Run ``script`` where the site's own scripts run, so its globals are there. patchright's
    ``page.evaluate`` runs in an isolated world (the page cannot see our code, our code cannot see
    the page's globals; the DOM is shared), vanilla playwright's in the page's own, so the choice is
    made here once and never depends on which engine imported. Measured on the 9222 Chrome
    2026-10-24: a global the page set read ``undefined`` through ``page.evaluate`` and ``number``
    through this."""
    if _CDP_ENGINE == "patchright":
        return page.evaluate(script, arg, isolated_context=False)
    return page.evaluate(script, arg)


# ── navigation that survives a dropped connection (2026-11-07) ─────────────────────────────────
# Chrome's errors for a connection that broke, as Page.goto reports them ("Page.goto:
# net::ERR_CONNECTION_CLOSED at https://www.rednote.com/"). A load that ran past Playwright's own
# timeout is a different error (TimeoutError) and is NOT retried here: the warmer reads it as
# "unprobed", and a 30 s wait repeated four times would eat a search's whole budget.
NAV_TRANSIENT_ERRORS = ("net::ERR_CONNECTION_CLOSED", "net::ERR_CONNECTION_RESET", "net::ERR_TIMED_OUT")
# Waits before retries 1..3. Three retries: on 2026-11-06 the direct route to rednote.com failed 2 of 4
# reads, so with that rate four independent attempts all fail with probability 0.5**4 = 6 %, against
# 50 % for one. The waits double so the attempts spread over about 14 s instead of hitting the same
# break; PROVISIONAL (no reading yet of how long a break lasts). Calibration: every retry writes a
# "cdp.nav_retry" warning naming the attempt; after a month, if the second attempt almost always works,
# shorten them, and if all four often fail inside one break, lengthen them.
NAV_RETRY_DELAYS_S = (2.0, 4.0, 8.0)


def nav_error_is_transient(exc: BaseException) -> bool:
    """True for a goto error that says the connection broke (see NAV_TRANSIENT_ERRORS)."""
    text = str(exc)
    return any(code in text for code in NAV_TRANSIENT_ERRORS)


def _goto_initial(page, url: str) -> Any:
    """The first navigation of a flow. The browsers do not take the airport-down backup route
    (eye.backup_route): while the airport is down, a failed navigation says so."""
    try:
        return page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        backup_route.annotate(exc)
        raise


def goto_retrying(page, url: str, *, timeout: int = 30000, wait_until: str = "domcontentloaded",
                  budget_s: Optional[float] = None,
                  delays: tuple = NAV_RETRY_DELAYS_S) -> Any:
    """``page.goto`` that retries a dropped connection (NAV_TRANSIENT_ERRORS) after each wait in
    ``delays``, same page, same exit: nothing about the route or the account changes between
    attempts. Any other error, and the last transient one, raises unchanged. ``budget_s`` bounds the
    whole navigation: a retry is not started when its wait would pass it, and each attempt's timeout
    is cut to what is left, so a caller running inside a fixed cap keeps the rest of its time.
    Each dropped attempt is noted (diag ``cdp.nav_retry``) before the wait; inside a cdp_call flow
    the note reaches the caller's diagnostic (the callback runs in the caller's context)."""
    start = time.monotonic()
    for attempt in range(len(delays) + 1):
        t = timeout
        if budget_s is not None:
            left_ms = int((budget_s - (time.monotonic() - start)) * 1000)
            t = max(1000, min(timeout, left_ms))
        try:
            return page.goto(url, wait_until=wait_until, timeout=t)
        except Exception as exc:  # noqa: BLE001 (classified below; only a dropped connection is retried)
            if attempt >= len(delays) or not nav_error_is_transient(exc):
                raise backup_route.annotate(exc)   # no backup route for the browsers: say so when down
            wait = delays[attempt]
            if budget_s is not None and time.monotonic() - start + wait >= budget_s:
                raise backup_route.annotate(exc)
            logger.warning("cdp.nav_retry: goto %s attempt %d failed (%s); retrying in %.0fs",
                           url, attempt + 1, str(exc)[:120], wait)
            diag.note("cdp.nav_retry", url=url, exc=exc,
                      body=f"attempt {attempt + 1} dropped the connection; retrying in {wait:.0f}s")
            time.sleep(wait)
    raise AssertionError("unreachable")  # pragma: no cover (the loop returns or raises)


# ── "substance is in the images" surfacing ──────────────────────────────────────
# Many social/forum sources (xiaohongshu carousels, zhihu answer screenshots, Discuz
# attachments, Quora/X/脉脉 image posts) hide the real content in IMAGES, not the text.
# These helpers let any CDP source surface the content-image URLs (doc.media) so the
# consuming agent can VIEW them with its own vision. OmniSeek does NOT OCR (free CJK OCR
# is poor on stylized images; the agent's vision is better + free) — it just surfaces.
_CONTENT_IMAGES_JS = (
    "()=>{const seen=new Set(),out=[];"
    "const chrome=el=>!!(el.closest&&el.closest('nav,header,footer,aside'));"
    "for(const i of document.querySelectorAll('img')){"
    "const s=i.currentSrc||i.src||'';if(!s)continue;"
    "const l=s.toLowerCase();"
    "if(l.startsWith('data:')||l.includes('avatar')||l.includes('/emoji')||l.includes('sprite')||l.includes('/icon'))continue;"
    "if(chrome(i))continue;"
    "if(i.naturalWidth>=300&&i.naturalHeight>=300){"
    "const b=s.split('?')[0];if(!seen.has(b)){seen.add(b);out.push(s);}}}"
    "return out.slice(0,15);}"
)


def images_from_page(page) -> list:
    """Content-image URLs from a rendered page (best-effort): large (>=300px each side), not
    avatar/icon/sprite/data-uri, not inside nav/header/footer/aside chrome, deduped. Returns
    [] on any failure. Pair with content_with_media() so the agent knows to view them."""
    try:
        return page.evaluate(_CONTENT_IMAGES_JS) or []
    except Exception:  # noqa: BLE001
        return []


def content_with_media(text: str, images: list) -> str:
    """If the page text is thin but content images exist, append a hint pointing the agent to
    the media field (image URLs) so it views them. Returns the (possibly-augmented) text."""
    text = (text or "").strip()
    if images and len(text) < 200:
        hint = (f"[The substance may be in the {len(images)} images: their URLs are in the media field, "
                f"look at them with omniseek_view]")
        return (text + "\n\n" + hint) if text else hint
    return text


# ── video notes ───────────────────────────────────────────────────────────────────────────────
# A video note's substance is SPOKEN. OmniSeek does not transcribe here; it hands the agent a URL
# omniseek_transcribe can fetch, which means the URL has to be a real one.
_VIDEO_SRC_JS = (
    "()=>{"
    "const v=document.querySelector('video');"
    "if(!v)return '';"
    "const s=v.currentSrc||v.src||'';"
    "if(s&&s.indexOf('blob:')!==0)return s;"
    "const el=v.querySelector('source');"
    "const t=(el&&el.src)||'';"
    "return t.indexOf('blob:')===0?'':t;}"
)

# Direct media on the wire. Deliberately NOT anchored to one CDN host: the point is the response
# being a playable stream, and a host allowlist would go stale the first time the CDN is renamed.
_VIDEO_WIRE_RE = re.compile(r"https?://[^\s\"'<>]+?\.(?:mp4|m3u8)(?:\?[^\s\"'<>]*)?", re.I)

# Player markers. Their PRESENCE is content: a video note can legitimately carry no body text, and
# a content gate that only looks for text reads such a note as an empty page (or, worse, as a login
# wall) and drops something perfectly readable.
VIDEO_PLAYER_SELECTORS = ("video", "xg-video-player", "[class*='player-container']")


def video_from_page(page) -> "Optional[str]":
    """A DIRECT video URL for the page's main <video>, or None.

    `blob:` is rejected rather than returned: it is a MediaSource handle valid only inside that
    Chrome process, so passing one to a transcriber fails later and further from the cause than
    returning None does. When this returns None on a page that clearly has a player, the URL is on
    the wire instead: see attach_video_sniffer()."""
    try:
        return (page.evaluate(_VIDEO_SRC_JS) or "").strip() or None
    except Exception:  # noqa: BLE001
        return None


def attach_video_sniffer(page) -> list:
    """Register a response listener that records direct video URLs as the page loads, and return
    the list it fills (ordered, deduped). Attach BEFORE navigating.

    This is the blob: case's only answer. The handler swallows everything: it runs on the page's
    event loop, where a raise would take down the navigation it is only observing."""
    seen: list = []

    def _on_video_resp(resp) -> None:
        try:
            u = resp.url or ""
            if _VIDEO_WIRE_RE.fullmatch(u) and u not in seen:
                seen.append(u)
        except Exception:  # noqa: BLE001
            pass

    try:
        page.on("response", _on_video_resp)
    except Exception:  # noqa: BLE001
        pass
    return seen


def video_with_origin(page, sniffed: "Optional[list]" = None) -> "tuple[Optional[str], Optional[str]]":
    """A direct video URL for this page AND the path that produced it: ``(url, origin)``.

    origin is "dom" (read off the <video> element), "wire" (only the response sniffer ever saw a
    direct stream -- the single answer for a blob:-fed player), or "unresolved" (url is None: it
    looks like a video note and NEITHER path yielded anything a transcriber can fetch).

    The DOM wins when both have something: it is the element the page is actually playing, while
    the wire may also have carried a preview or a neighbouring card's stream.

    This is ONE helper rather than an ``or`` in each adapter because the ORIGIN is the only way to
    learn, from production output, WHICH path actually fires. Before this stamp existed the two were
    indistinguishable in every document OmniSeek had ever returned, which is how a success once got
    attributed to the DOM path on no evidence at all. Do not write a verdict here from memory: read
    ``metadata.video_src`` off real notes."""
    url = video_from_page(page)
    if url:
        return url, "dom"
    for candidate in (sniffed or []):
        if candidate:
            return candidate, "wire"
    return None, "unresolved"


def video_metadata(url: "Optional[str]", origin: "Optional[str]", *, has_player: bool) -> dict:
    """The video keys a document should carry; ``{}`` when the note has no video at all.

    A note WITH a player but WITHOUT a URL still gets ``video_src: "unresolved"``, and that row is
    the point: it is the denominator for "does the wire path ever fire". Emitting nothing there
    would make a video note we could not read look exactly like an image note, and a traffic sample
    could then never separate "the sniffer never fires" from "no blob-only note ever came through".

    A URL handed over with no origin is stamped "unknown" rather than assumed: a wrong label is
    worse than a visibly missing one, because the whole purpose of the field is measurement."""
    if url:
        return {"video_url": url, "video_src": origin or "unknown"}
    return {"video_src": "unresolved"} if has_player else {}


def content_with_video(text: str, video_url: "Optional[str]", *, has_player: bool) -> str:
    """Append the video-note hint when the page is a video note.

    Names BOTH readers, because a video note carries content on two tracks and either one alone
    silently loses the other. Measured on the first real note this shipped for: the audio was
    background music and every fact was burned into the frames (a schedule, 思考中, working...).
    A hint naming only the transcriber sends the agent to read the music, come back empty, and
    conclude the note has nothing, which is worse than no hint because it reads as a check that
    was performed. The blob: case says so plainly: without a URL neither reader can be used."""
    text = (text or "").strip()
    if not (video_url or has_player):
        return text
    hint = ("[视频笔记:干货在视频里,两条轨都要看。metadata.video_url 可直接喂两件工具:"
            "omniseek_view(kind=video)读画面(字幕 / 屏幕内容 / 演示),omniseek_transcribe 取口述。"
            "只做其一会漏内容:不少笔记的音轨只是背景音乐,事实全在画面上]"
            if video_url else
            "[视频笔记:干货在视频里,但播放器只给出 blob: 地址,取不到直链,"
            "omniseek_view 与 omniseek_transcribe 都用不上]")
    return (text + "\n\n" + hint) if text else hint

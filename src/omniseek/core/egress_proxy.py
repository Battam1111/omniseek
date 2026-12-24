"""The proxy this computer's other programs use, asked for in one place by every client of OmniSeek.

A browser follows the HTTP(S)_PROXY variables or the system's proxy setting (what the "system proxy" switch
of a proxy app sets). httpx follows them only in a client built without a transport of its own, and libcurl
follows only the variables. The shared pool and safe_fetch bring their own transports, so until 2026-12-24
they went out directly whatever the computer said: behind a proxy app that has no TUN, or behind a company
proxy, almost every foreign source timed out. Now each request asks ``for_url`` first:

  - the shared pool and the modules' own pooled clients, in ``backup_route.AsyncBackupTransport``;
  - the SSRF guard and ``safe_fetch``: a direct connection is pinned to the checked address, but a proxy is
    given the NAME and looks it up itself (the address this side gets may be a poisoned one);
  - the libcurl tier (``http._acurl_hops`` and the ``curl`` module).

The setting is read again every few seconds, so switching a proxy app on or off needs no restart. With no
proxy set (a server deployment) a request costs one comparison more than before.

A PAC script (an automatic configuration address) is not read.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Optional
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import anyio

logger = logging.getLogger(__name__)

# How long one reading is used: a sweep of a hundred sources reads the setting once or twice, and a proxy
# app that was just switched on counts at the next question.
TTL_S = 5.0

_KINDS = ("http", "https", "all")
_lock = threading.Lock()
_read_at: Optional[float] = None
_proxies: dict = {}    # {"http" | "https" | "all": proxy address}, empty when this computer uses none
_chosen: dict = {}     # {(scheme, host): proxy or None} under the current reading


def _spelled(proxy: str) -> str:
    """``proxy`` in a spelling httpx takes. ``socks://`` (what GNOME and some proxy apps write) and
    ``socks4://`` (what the standard library makes of a Windows "socks=" entry) are the SOCKS port of a
    proxy app, which speaks SOCKS 5 too."""
    proxy = proxy.strip()
    scheme, sep, rest = proxy.partition("://")
    if not sep:
        return "http://" + proxy
    return "socks5://" + rest if scheme.lower().startswith("socks") else proxy


def _current() -> dict:
    """The proxies this computer sets now, at most TTL_S old."""
    global _read_at, _proxies, _chosen
    if _read_at is None or time.monotonic() - _read_at >= TTL_S:
        with _lock:
            if _read_at is None or time.monotonic() - _read_at >= TTL_S:
                try:
                    found = {k: _spelled(v) for k, v in getproxies().items() if k in _KINDS and v and v.strip()}
                except Exception as exc:  # noqa: BLE001: an unreadable setting must not stop a request
                    logger.warning("the system's proxy setting could not be read: %s", exc)
                    found = {}
                if found != _proxies:
                    logger.info("requests go %s", "through " + ", ".join(sorted(set(found.values())))
                                if found else "out directly (the proxy setting was switched off)")
                _proxies, _chosen = found, {}
                _read_at = time.monotonic()
    return _proxies


def in_use() -> bool:
    """Whether this computer sets a proxy at all."""
    return bool(_current())


def for_url(url: str) -> Optional[str]:
    """The proxy a request for ``url`` goes through ("http://host:port", "socks5://host:port"), or None when
    the computer uses none or exempts this host. Call it off the event loop (``afor_url`` does): macOS
    compares exempt address ranges by looking the host up."""
    proxies = _current()
    if not proxies:
        return None
    chosen = _chosen
    parts = urlsplit(url)
    key = (parts.scheme.lower(), (parts.hostname or "").lower())
    if key not in chosen:
        proxy = proxies.get(key[0]) or proxies.get("all")
        chosen[key] = proxy if proxy and key[1] and not proxy_bypass(key[1]) else None
    return chosen[key]


async def afor_url(url: str) -> Optional[str]:
    """``for_url`` from the event loop; no thread is taken while the computer uses no proxy."""
    if not _current():
        return None
    from omniseek.core import portal   # portal's importers include this module's
    return await anyio.to_thread.run_sync(for_url, url, limiter=portal.IO_LANE)


def for_curl(proxy: str) -> str:
    """The same proxy for libcurl, whose plain ``socks5://`` would look the host up on this side."""
    return "socks5h://" + proxy[len("socks5://"):] if proxy.startswith("socks5://") else proxy


def _settle_env() -> None:
    """Rewrite this process's proxy variables in the spelling above. A client that reads them itself (a
    one-off download, a library's model fetch) otherwise fails while it is being built: httpx raises on
    ``socks://``."""
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy") and os.environ[name].strip():
            os.environ[name] = _spelled(os.environ[name])


_settle_env()

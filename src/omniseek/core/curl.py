"""The shared curl_cffi entry point for modules that send through libcurl themselves.

Some sources need curl_cffi's browser TLS fingerprint (anti-bot hosts) and keep their own request or
session calls instead of the shared tier (``http.get_impersonated``). Importing ``curl_cffi.requests``
directly, their responses would reach nothing of OmniSeek: no rate-limit readings for the upstream health
block, no Retry-After deferral, and a health check that got HTTP 429 could only report "fetch failed"
(down) instead of "not verified".

They import this module instead (``from omniseek.core import curl as _creq``): the same ``get`` /
``post`` / ``request`` / ``Session`` they used, and every response is recorded once, on its own host,
through ``upstreams.observe_response`` (which also feeds a running health check's ledger, see
``_probe``), and an error body that says it is a rate limit is noted for that ledger too. Nothing else
changes: same arguments, same return values, same exceptions; redirects are still followed inside
libcurl. Importing this module raises ImportError when curl_cffi is missing, exactly like the import
it replaces, so each module's own fallback stays as it was.

A failed request (an error answer, 4xx / 5xx, or an exception) is also noted for an armed failure
capture (``diag``), with its HTTP status, so a health check or a search drill can say what the upstream
answered ("HTTP 504", not "fetch failed"); ``failure(exc)`` words an exception the same way for a
module that reads the status through ``raise_for_status``.

While the airport is down, a request that could not connect is sent once more through own_egress's mixed
port (eye.backup_route.curl_send), unless the caller set its own proxy or streams the body.

In cache-only mode a request raises ``cache.CacheOnlyMiss`` and nothing is sent.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from curl_cffi import curl as _handles
from curl_cffi import requests as _real   # http.py's own curl tier takes it from here too

from omniseek.core import _guard, _probe, backup_route, diag, egress_proxy, upstreams

_BODY_PEEK = 2000   # characters of an error body read for the rate-limit words


def _certificates_from_memory() -> None:
    """Give libcurl the certificate bundle itself instead of its path.

    On Windows libcurl opens that path in the system's code page, while curl_cffi writes it in UTF-8 whenever
    Python runs in UTF-8 mode, which every registration of this server sets. Under a user folder with a Chinese
    name each request then ended in "error adding trust anchors" (77). A request with a ``verify`` path of its
    own keeps it."""
    from curl_cffi._wrapper import ffi, lib

    bundle = Path(_handles.DEFAULT_CACERT).read_bytes()
    text = ffi.new("char[]", bundle)
    # struct curl_blob {void *data; size_t len; unsigned int flags;}; flags 0: libcurl keeps no copy of its own
    blob = ffi.new("uint64_t[3]", [int(ffi.cast("uintptr_t", text)), len(bundle), 0])

    def ensure(self, _alive=text) -> None:
        if not (self._skip_cacert or self._is_cert_set):
            for option in (_handles.CurlOpt.CAINFO_BLOB, _handles.CurlOpt.PROXY_CAINFO_BLOB):
                self._check_error(lib._curl_easy_setopt(self._curl, option, blob), "set cacert")

    _handles.Curl._ensure_cacert = ensure


if os.name == "nt" and not _handles.DEFAULT_CACERT.isascii():
    _certificates_from_memory()


def _record(method: str, url: str, resp: Any) -> Any:
    """Record one response (never raises; a stub without the attributes records nothing)."""
    try:
        where = str(getattr(resp, "url", "") or url)
        upstreams.observe_response(where, resp)
        status = getattr(resp, "status_code", None)
        if isinstance(status, int) and status >= 400:
            text = str(getattr(resp, "text", "") or "")[:_BODY_PEEK]
            if status != 429:
                _probe.note_error_body(status, text, where=where)
            diag.note(f"curl.{str(method).lower()}", method=str(method), url=where, status=status, body=text or None,
                      retry_after=diag.retry_after_of(getattr(resp, "headers", None)))
    except Exception:  # noqa: BLE001 (recording must never break an egress)
        pass
    return resp


def _failed(method: str, url: str, exc: BaseException) -> None:
    diag.note(f"curl.{str(method).lower()}", method=str(method), url=url, exc=exc)


def failure(exc: BaseException) -> str:
    """One failed curl_cffi call, worded with its HTTP status when it carries a response (the
    ``HTTPError`` of ``raise_for_status``): "HTTP 504 Gateway Timeout", else "<type>: <message>"."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and status > 0:
        reason = str(getattr(resp, "reason", "") or "").strip()
        return f"HTTP {status}" + (f" {reason}" if reason else "")
    return f"{type(exc).__name__}: {str(exc)[:80]}"


def _send(do, url: str, kwargs: dict, own_route: bool = False):
    """``do(**kwargs)``, through this computer's own proxy when it sets one (eye.egress_proxy: libcurl
    reads the proxy variables but not the system's setting), else through the backup route when it may
    take it (see the module docstring)."""
    if own_route or kwargs.get("proxy") or kwargs.get("proxies"):
        return do(**kwargs)
    proxy = egress_proxy.for_url(url)
    if proxy:
        return do(**{**kwargs, "proxy": egress_proxy.for_curl(proxy)})
    if kwargs.get("stream"):
        return do(**kwargs)
    return backup_route.curl_send(url, lambda proxy: do(**kwargs, proxy=proxy) if proxy else do(**kwargs))


class Session(_real.Session):
    """``curl_cffi.requests.Session`` whose every response is recorded (see the module docstring)."""

    def request(self, method, url, *args, **kwargs):  # type: ignore[override]
        _guard.refuse_cache_only(url)
        try:
            if args:
                resp = super().request(method, url, *args, **kwargs)
            else:
                resp = _send(lambda **kw: super(Session, self).request(method, url, **kw), url, kwargs,
                             own_route=bool(getattr(self, "proxies", None) or getattr(self, "proxy", None)))
        except Exception as exc:
            _failed(method, url, exc)
            raise
        return _record(method, url, resp)


def request(method: str, url: str, **kwargs: Any):
    """``curl_cffi.requests.request`` with the response recorded."""
    _guard.refuse_cache_only(url)
    try:
        resp = _send(lambda **kw: _real.request(method, url, **kw), url, kwargs)
    except Exception as exc:
        _failed(method, url, exc)
        raise
    return _record(method, url, resp)


def get(url: str, **kwargs: Any):
    return request("GET", url, **kwargs)


def post(url: str, **kwargs: Any):
    return request("POST", url, **kwargs)

"""Test the proxy nodes and switch OmniSeek's exit node when sources broke because of it.

OmniSeek reaches the web through the operator's proxy app (Clash Verge's mihomo, its TUN), and the app
sends OmniSeek's hosts to ONE node, the one its selector ``where.PROXY_SELECTOR`` picks. When that node
breaks (the Hong Kong nodes dropped every handshake to a batch of sites) or a site starts
refusing its address (2026-11-04: SiteGround's captcha and v2ex turned away the Japan Z11 address), a
batch of sources goes down until someone tests the nodes and switches by hand. This module does that.

Why the nodes are tested through own_egress and not by switching the selector: switching the selector to
test would move every other request of OmniSeek with it. The app's own delay probe cannot tell a refused
address from a working one (one request, any answer counts; measured 11-04 with expected=200 on Z11:
"ok" while the page answered 202). own_egress reads the same subscription, so the node names are the same;
it has a select group and a local port only for this (config.template.yaml, listener ``probe``; its
generator writes the port, the group and the control socket into state.json). Switching that group
moves no traffic but ours.

One sweep (``sweep``), from the source-health job when a run found sources newly down or newly degraded,
or by hand (``python -m omniseek.core.exit_node <source> ...`` from the release directory with
``PYTHONPATH=src`` and the live eye's own interpreter: OmniSeek-http launchd job starts it through
``/bin/sh``, so take the interpreter from the process listening on OmniSeek's port, ``ps -p <pid> -o command=``):
  1. The addresses the failing sources failed on this round (the diag records the health probe tapped;
     a source that left none takes no part), one per host.
  2. Through the test port, on the node the selector uses now, with OmniSeek's own User-Agent (never a
     browser's: zenodo refuses a faked browser), or, for an address whose failure record names the
     request headers its source sent (diag.note ``headers``: levels.fyi answers only a browser's
     navigation request), with those; and with the method the record names (diag.note
     ``method``: a POST-only API answers a GET 404 or 405 on a node that reaches it, so the sweep used
     to read it as a wall and no node could ever pass): every fetch answering (``_ok``) means it was a blip:
     logged, no sweep, no notice (a notice per blip of a flapping feed would only be noise).
  3. Each node of the selector that is in own_egress's own pool (the members of its region groups: the
     template's filters already leave out Hong Kong and the notice entries) and whose name carries no
     billing rate above 1 (``_rate``), best first by own_egress's own health readings; then, after all of
     them, the members of own_egress's last-resort group (state.json ``last_group``: the free and
     download-only nodes, 12-03 the only ones that answered while the whole IEPL line was down). The rate matters because the selector stays where it is put: every request this
     machine sends through the proxy app goes out on the pick until the next sweep (or, on a last-resort
     node, until the return check below), so a 2x node doubles
     what all of it costs (11-04 23:02 live: the first passing node was the Taiwan Z01 x2 node; own_egress's
     own fallback can hold a 2x node only while every cheaper region is down and leaves it by itself).
     For each: switch the test group to it, fetch those addresses and the four references (REFERENCES). The first
     node in that order where every fetch answers wins and the sweep stops there (11-04 live: testing
     every node to pick the fastest kept OmniSeek on the refused node for ten minutes, while the first
     node in own_egress's order passed). "Answers" is 200, 401 (a keyed API refetched without its key,
     ``_ok``), a rate limit (429; 403 with x-ratelimit-remaining 0, which is how GitHub's unauthenticated API answers on an address whose
     hourly allowance own_egress's own health checks spend), or 400, 411, 415 or 422: the server read the
     request and turned down its content (``_BODY_REFUSED``: a refetch goes without the body and the key its
     source sent, which are never recorded). Each means the node reaches the site. A node is started
     only while its worst case and what must follow still fit before the deadline (see ``sweep``).
     A host that failed on every node read, the one in use included (``_down_everywhere``: the site
     turns everybody away, as export.arxiv.org's API did from 2026-12-02), cannot be fixed by a switch:
     when no node passes everything, such hosts are left out and the first node passing the rest wins;
     the notice names them. When the rest answer on the node in use as well, that was a blip as in 2:
     nothing is switched (2026-12-25: a dead site beside hosts that were fine moved OmniSeek to another node).
  4. A winner: switch the selector to it (only the selection; no rule, no config file), fetch the
     addresses again on the default route (less the hosts left out in 3); every fetch answering keeps it, anything else switches back. No winner: no
     switch. Every sweep ends with one notice through the push outlet saying what it did and why.
  5. A switch that did not help (rolled back: the hosts still fail on the default route, so the proxy
     app's rules send them to another group, not the selector) is remembered in <state>/exit-node-futile.json:
     the hosts that still failed and when (before, every health run that
     found the same hosts down switched for nothing and sent the same notice again). A later sweep whose
     failing hosts are all in one such batch, less than FUTILE_TTL_S old, fetches them once on the default
     route: if none answers it tests and switches nothing and says why (at most one notice per batch a
     day); a host of a batch answering on the default route, in that round or any other, drops the batch.

Leaving the last resort (``return_from_last``, after every source-health run whose sweep did not just
switch): a sweep moves the selector only when sources break, so a pick on a last-resort node stayed
there after the outage it was made for (12-03: switched to the Japan download-only x0.01 node while
the IEPL line was down 15:50 to 17:41, still on it at 20:36; GitHub TLS handshakes through it took 0.3
to 3.1 s and timed out twice, against 0.2 to 0.4 s on Japan Z01 IEPL). When the selector is on a member
of ``last_group`` that is in no region group, the check tests the pool nodes of step 3 (same order, same
rate cap) on the four REFERENCES through the test port, switches the selector to the first passing one
and verifies it as step 4 does, with the REFERENCES on the default route (failing switches back). A
switch, a switch back or a failed switch sends one notice; nothing to do, or no pool node passing yet,
sends none (the next health run tries again). Each check records in <state>/exit-node-return.json whether
own_egress's own fallback was on the airport at the time (``main_up``): a check finding no pool node while it
was is a selector that cannot come back, and the scheduled standby check alerts on it.

The standby drill (``standby_drill``, after every source-health run while the airport is up): the same
selection with every pool node treated as failing for that one call (``_candidates(..., down=pool)``)
must pick a last-resort node that answers through the test port, and the return check, as if the selector
were on that pick and without switching anything (``_return_locked(..., on=pick, commit=False)``), must
pick a pool node to come back to. The proxy app's selector never moves; only own_egress's test group does.
The result goes to <state>/exit-node-standby.json for the scheduled checks. After it, in the same file
(``backup_route``), OmniSeek's airport-down backup route is walked the same way (eye.backup_route.drill:
the airport taken as down for one judgment, one GET through the relay exit, the judgment back on the
airport). By hand: ``python -m omniseek.core.exit_node --standby``
(same interpreter and directory as a hand sweep, above).
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import logging
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urlparse

import httpx

from omniseek import where

log = logging.getLogger(__name__)

# The four sites the 2026-10-21 hand sweep used to judge a node (crossref, zenodo, a CMU blog, GitHub's
# API): sources OmniSeek depends on, behind different networks. A node must pass them too, so a switch
# made for a few sources cannot break the rest.
REFERENCES = (
    "https://api.crossref.org/works?rows=0",
    "https://zenodo.org/api/records?size=1",
    "https://blog.ml.cmu.edu/feed/",
    "https://api.github.com/zen",
)

# Records whose address was never sent anywhere: OmniSeek's own gate or its SSRF guard held it back.
_NOT_SENT_MARKERS = ("request not sent", "blocked SSRF-class target")
# A redacted address (a key taken out: diag's mask, omniseek.redact's) cannot be fetched again as it was.
_MASKS = ("<redacted>", "***")


def _limit_s() -> float:
    """One request's bound: OmniSeek's own request timeout (http.DEFAULT_TIMEOUT), so a node "answers"
    exactly when OmniSeek's own fetch would. Every time bound of a sweep is a multiple of it."""
    from omniseek.core import http
    return float(http.DEFAULT_TIMEOUT)


def _user_agent(url: str) -> str:
    from omniseek.core import http, upstreams
    return upstreams.user_agent_for(url) or http.USER_AGENT


def failed_urls(records: list) -> list[str]:
    """The addresses in a probe's failure records (diag.tap) that can be fetched again: http(s), public
    host, not held back by OmniSeek itself, no redacted part. In order, without repeats."""
    out: list[str] = []
    for rec in records or ():
        if not isinstance(rec, dict):
            continue
        url = str(rec.get("url") or "")
        body = str(rec.get("body") or "")
        if any(m in body for m in _NOT_SENT_MARKERS) or any(m in url for m in _MASKS):
            continue
        p = urlparse(url)
        host = (p.hostname or "").lower()
        if p.scheme not in ("http", "https") or not host or host == "localhost" or host.endswith(".local"):
            continue
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                continue
        except ValueError:
            pass
        if url not in out:
            out.append(url)
    return out


def failed_hosts(records: list) -> set:
    """The hosts of ``failed_urls(records)``."""
    return {urlparse(u).hostname for u in failed_urls(records)} - {None}


# What a failure record says about the network. The health page listed every host a failing
# source touched as "unreachable": 11-16 the Xianyu source was only logged out (its record is the
# adapter's own xianyu.login note, the page itself answered) and www.goofish.com read as a dead host.
# A record is a NETWORK failure only when no answer came back: no HTTP status, and the exception diag
# recorded ("<type name>: <message>") is a transport one, from httpx, the socket layer, ssl, or libcurl
# with a resolve / connect / timeout / TLS / empty-reply code. Anything else answered or is the
# source's own verdict (login, risk control, parse), named by its status or its helper.
NETWORK = "network"
_NETWORK_EXC = frozenset({
    "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "TimeoutException",
    "NetworkError", "ReadError", "WriteError", "CloseError", "RemoteProtocolError", "ProxyError",
    "TransportError", "ConnectionError", "ConnectionRefusedError", "ConnectionResetError",
    "ConnectionAbortedError", "TimeoutError", "gaierror", "herror", "SSLError", "SSLCertVerificationError",
    "SSLEOFError", "SSLZeroReturnError",
})
_CURL_NETWORK = re.compile(r"curl: \((?:5|6|7|28|35|52|55|56)\)")


def failure_kind(rec: dict) -> str:
    """One failure record's kind: ``NETWORK`` (no answer came back), ``HTTP <status>`` (the site
    answered), else the helper that noted it (``xianyu.login``: the source's own verdict)."""
    status = rec.get("status")
    if isinstance(status, int):
        return f"HTTP {status}"
    exc = str(rec.get("exc") or "")
    name = exc.split(":", 1)[0].strip().rsplit(".", 1)[-1]
    if name in _NETWORK_EXC or (name in ("RequestsError", "CurlError") and _CURL_NETWORK.search(exc)):
        return NETWORK
    return str(rec.get("helper") or "?")


def failed_host_kinds(records: list) -> dict:
    """{host of ``failed_hosts(records)``: the sorted kinds (``failure_kind``) of its records}. A host
    is unreachable on the network only when every kind is ``NETWORK``."""
    keep = set(failed_urls(records))
    out: dict = {}
    for rec in records or ():
        if not isinstance(rec, dict) or str(rec.get("url") or "") not in keep:
            continue
        host = urlparse(str(rec["url"])).hostname
        if host:
            out.setdefault(host, set()).add(failure_kind(rec))
    return {h: sorted(k) for h, k in out.items()}


def only_hosts(records: list, hosts: set) -> list:
    """The records whose address is on one of ``hosts``."""
    return [r for r in records or () if isinstance(r, dict) and urlparse(str(r.get("url") or "")).hostname in hosts]


def refetch_headers(records: list) -> dict:
    """{address: the request headers its failure record says a refetch must send} for the records that
    carry them (diag.note ``headers``: a site that answers only a browser's navigation request, levels.fyi
    behind AWS WAF). An address without them is refetched with OmniSeek's own User-Agent."""
    out: dict = {}
    for rec in records or ():
        if isinstance(rec, dict) and isinstance(rec.get("headers"), dict) and rec.get("url"):
            out.setdefault(str(rec["url"]), dict(rec["headers"]))
    return out


def refetch_methods(records: list) -> dict:
    """{address: HTTP method} for the records that name one other than GET (diag.note ``method``). An
    address without one is refetched with GET."""
    out: dict = {}
    for rec in records or ():
        if isinstance(rec, dict) and isinstance(rec.get("method"), str) and rec.get("url"):
            out.setdefault(str(rec["url"]), rec["method"].upper())
    return out


def _targets(failed: dict) -> tuple[list[str], dict, list[str], dict]:
    """``failed`` {source: [failure records]} -> (one address per host, {host: [sources]}, the sources
    that left no address, {address: {"headers": ..., "method": ...}} for the addresses whose record names
    either). One per host: a node's address is refused or reached per host, and it keeps the number of
    fetches per node at the number of hosts."""
    urls: list[str] = []
    by_host: dict[str, list[str]] = {}
    none: list[str] = []
    reqs: dict = {}
    for src in sorted(failed):
        mine = failed_urls(failed[src])
        hdrs = refetch_headers(failed[src])
        meths = refetch_methods(failed[src])
        if not mine:
            none.append(src)
        for u in mine:
            h = urlparse(u).hostname or u
            if h not in by_host:
                by_host[h] = []
                urls.append(u)
                req = {k: v for k, v in (("headers", hdrs.get(u)), ("method", meths.get(u))) if v}
                if req:
                    reqs[u] = req
            if src not in by_host[h]:
                by_host[h].append(src)
    return urls, by_host, none, reqs


class _Mihomo:
    """A mihomo control socket (the proxy app's, or own_egress's): read a group, read the proxies, select."""

    def __init__(self, sock: str, limit_s: float):
        self.sock = sock
        self._c = httpx.Client(transport=httpx.HTTPTransport(uds=sock), base_url="http://mihomo",
                               timeout=limit_s, trust_env=False)

    def close(self) -> None:
        self._c.close()

    def group(self, name: str) -> dict:
        r = self._c.get("/proxies/" + quote(name, safe=""))
        r.raise_for_status()
        return r.json()

    def proxies(self) -> dict:
        r = self._c.get("/proxies")
        r.raise_for_status()
        return r.json().get("proxies") or {}

    def select(self, group: str, node: str) -> None:
        r = self._c.put("/proxies/" + quote(group, safe=""), json={"name": node})
        if r.status_code != 204:
            raise RuntimeError(f"选 {node} 回了 HTTP {r.status_code}")
        now = self.group(group).get("now")
        if now != node:
            raise RuntimeError(f"选了 {node}，组里现在是 {now}")


# What a server that was reached answers a request whose content it turns down: a malformed or empty body
# (400), no Content-Length (411), no or another Content-Type (415), a body or a field it cannot process
# (422). A refetch carries neither the body nor the key its source sent (diag never records them), so on a
# node that reaches the site these are its answer: 11-19 statcan_wds's POST-only call, sent bodiless,
# answered 415; 12-25 Brave's search API answered a GET without its key 422 (the key is a required field
# there), and until then only other methods were read this way, so a used-up monthly credit had all 18
# nodes tested for nothing.
# No wall in OmniSeek's records answers one of them: walls answer 202, 403 or 405 (SiteGround, Cloudflare,
# AWS WAF in front of levels.fyi). 405 is not here: a refetch with the source's own method gets 405 only
# from such a wall.
_BODY_REFUSED = frozenset({400, 411, 415, 422})


def _fetch_one(client: httpx.Client, url: str, req: Optional[dict] = None) -> tuple[Optional[int], float, str]:
    """One refetch of ``url`` with the method and headers ``req`` names (GET and OmniSeek's own User-Agent
    when it names none). The third part marks an answer ``_ok`` takes although its status is not 200 or
    401: ``限流`` (a rate limit), ``不认请求`` (turned down for its content, ``_BODY_REFUSED``)."""
    req = req or {}
    method = req.get("method") or "GET"
    t0 = time.monotonic()
    try:
        with client.stream(method, url, headers=req.get("headers") or {"User-Agent": _user_agent(url)}) as r:
            limited = r.status_code == 429 or (r.status_code == 403
                                               and r.headers.get("x-ratelimit-remaining") == "0")
            refused = r.status_code in _BODY_REFUSED
            return r.status_code, time.monotonic() - t0, "限流" if limited else ("不认请求" if refused else "")
    except Exception as exc:  # noqa: BLE001 -- any failure is a reading, never a crash of the sweep
        return None, time.monotonic() - t0, type(exc).__name__


def _fetch_round(urls: list[str], proxy: Optional[str], limit_s: float, reqs: Optional[dict] = None) -> dict:
    """Fetch ``urls`` at once through ``proxy`` (None = this machine's default route, which is the
    proxy app's TUN for OmniSeek), each with GET and OmniSeek's own User-Agent, or with the method and the
    headers ``reqs`` {address: {"headers": ..., "method": ...}} names for it (the ones its source
    sent, ``_targets``), on fresh connections (a kept-alive
    one would stay on the node it was opened on). Only the status is read. The round returns within
    ``limit_s``: a fetch still running then reads as timed out. {url: (status or None, seconds, error)}."""
    client = httpx.Client(proxy=proxy, trust_env=False, follow_redirects=True, timeout=limit_s,
                          limits=httpx.Limits(max_keepalive_connections=0))
    pool = ThreadPoolExecutor(max_workers=max(1, len(urls)), thread_name_prefix="exit-node")
    futs = {pool.submit(_fetch_one, client, u, (reqs or {}).get(u)): u for u in urls}
    done, pending = wait(futs, timeout=limit_s)
    out = {}
    for f, u in futs.items():
        out[u] = f.result() if f in done else (None, limit_s, "超时")
    pool.shutdown(wait=False, cancel_futures=True)
    if not pending:
        client.close()  # with fetches still running the client is left to them; they end at their own timeout
    return out


def _ok(v) -> bool:
    """One fetch answered: 200, 401, or what ``_fetch_one`` marks (a rate limit; a refetch turned down for
    its content): the node reaches the site. A failure record never carries the key its source sent
    (diag.note drops credential headers), so a keyed API answers every refetch 401 (llm_leaderboard, 11-10)
    or 422 (Brave, 12-25) on a node that reaches it; a wall answers 202, 403 or 405, never one of these."""
    return v[0] in (200, 401) or v[2] in ("限流", "不认请求")


def _all_ok(reading: dict) -> bool:
    return bool(reading) and all(_ok(v) for v in reading.values())


def _without(reading: dict, hosts: set) -> dict:
    """``reading`` less the fetches of ``hosts``."""
    return {u: v for u, v in reading.items() if urlparse(u).hostname not in hosts}


def _down_everywhere(urls: list[str], pre: Optional[dict], readings: dict) -> set:
    """The hosts of the failing sources that failed on every node read (the node in use too, when it was
    read): the site turns everybody away, so no switch helps them, and they must not hold back the
    switch the other hosts need. 2026-12-02: export.arxiv.org/api answered 403 on all nine nodes (and to
    every outside vantage point), so no node could pass "every fetch answers" and lemire.me, refused
    only by the node in use and fine on seven others, stayed down. At least two nodes must have been
    read, else one bad node would look like the whole world."""
    rounds = [r for r in ([pre] if pre else []) + list(readings.values()) if "_switch" not in r]
    if len(rounds) < 2:
        return set()
    out = set()
    for h in {urlparse(u).hostname for u in urls} - {None}:
        seen = [[v for u, v in r.items() if urlparse(u).hostname == h] for r in rounds]
        if all(vals and not any(_ok(v) for v in vals) for vals in seen):
            out.add(h)
    return out


def _total_s(reading: dict) -> float:
    return sum(v[1] for v in reading.values())


def _bad(reading: dict) -> str:
    """The failed fetches of one reading, short: ``host 202, host2 ConnectError``."""
    parts = []
    for u, (st, _s, err) in reading.items():
        if not _ok((st, _s, err)):
            parts.append(f"{urlparse(u).hostname} {st if st is not None else err}")
    return ", ".join(parts)


# The billing rate the subscription writes as the last part of a node's name ("... | x2", "... | x0.8").
_RATE = re.compile(r"[x×]\s*(\d+(?:\.\d+)?)\s*$", re.IGNORECASE)


def _rate(name: str) -> float:
    """A node's billing rate from its name; 1 when the name carries none."""
    m = _RATE.search(name.rsplit("|", 1)[-1].strip())
    return float(m.group(1)) if m else 1.0


def _order(candidates: list[str], known: dict) -> list[str]:
    """Best first by own_egress's own health readings of each node (its provider checks every node against
    api.github.com every minute): alive before dead, then the lower last delay; a node it has no reading
    of comes after, in the selector's order. A measurement, not a choice of ours."""
    def key(item):
        i, name = item
        p = known.get(name) or {}
        hist = p.get("history") or []
        delay = (hist[-1] or {}).get("delay") if hist else None
        alive = p.get("alive") is True
        return (0 if alive else 1, delay if isinstance(delay, (int, float)) and delay > 0 else float("inf"), i)
    return [n for _i, n in sorted(enumerate(candidates), key=key)]


def _notify(title: str, body: str) -> None:
    """One notice through the push outlet, under the source-health job's source (its route reaches the
    operator who owns OmniSeek's exit). Fail-open, as every infra alert."""
    try:
        from omniseek.core import notify
        notify.alert(title, body, source="eye.infra_jobs")
    except Exception as exc:  # noqa: BLE001
        log.debug("exit-node notice swallowed (%s)", exc)


def _own_egress_probe() -> tuple[Optional[dict], str]:
    """(port, group, control socket) of own_egress's test port from its state file, or (None, why)."""
    path = where.own_egress_state()
    if path is None:
        return None, "这套部署没有 own_egress"
    try:
        st = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"读不了 own_egress 的 state.json（{type(exc).__name__}）"
    port, group, sock = st.get("probe"), st.get("probe_group"), st.get("control_sock")
    skipped = st.get("regions_skipped") or []
    pool = [f"{st['group']}-{r}" for r in (st.get("regions") or []) if r not in skipped] if st.get("group") else []
    if not (isinstance(port, int) and group and sock and pool):
        return None, "own_egress 的 state.json 里没有测试口 probe、probe_group、control_sock 或地区组 group、regions"
    return {"port": port, "group": group, "sock": sock, "pool": pool, "last": st.get("last_group"),
            "auto": st.get("group"), "relay": (st.get("relay_sg") or {}).get("name")}, ""


def _main_up(egress: "_Mihomo", eg2: dict) -> Optional[bool]:
    """Whether own_egress's own fallback group (``auto``) is on the airport right now: its ``now`` is neither
    the relay backup exit nor the last-resort group (the same reading eye.backup_route takes as "the
    whole airport is down"). None when it cannot be read."""
    if not eg2.get("auto"):
        return None
    try:
        now = egress.group(eg2["auto"]).get("now")
    except Exception:  # noqa: BLE001
        return None
    return bool(now) and now not in (eg2.get("relay"), eg2.get("last"))


def _pool_and_last(eg2: dict, known: dict) -> tuple[set, set]:
    """(the members of own_egress's region groups, the members of its last-resort group that are in none of
    them), from own_egress's own proxies ``known``."""
    pool = {n for g in eg2["pool"] for n in ((known.get(g) or {}).get("all") or [])}
    last = set((known.get(eg2.get("last")) or {}).get("all") or []) - pool if eg2.get("last") else set()
    return pool, last


def _pick(sel: dict, have: set, members: set, original: Optional[str], known: dict) -> list[str]:
    """The selector's nodes that own_egress's test group can reach and ``members`` holds, other than
    ``original``, billing rate not above 1, in own_egress's order (``_order``)."""
    return _order([m for m in (sel.get("all") or [])
                   if m in have and m in members and m != original and _rate(m) <= 1], known)


def _candidates(sel: dict, have: set, pool: set, last: set, original: Optional[str], known: dict,
                down: frozenset = frozenset()) -> list[str]:
    """A sweep's order: the pool nodes (``_pick``), then the last-resort ones (12-03: while the whole IEPL
    line was down only they answered). ``down`` holds nodes this one call treats as failing without
    testing them; a sweep passes none. The standby drill passes the pool, so the order it gets is the
    one a sweep would walk with every pool node broken (``standby_drill``)."""
    return [n for n in _pick(sel, have, pool, original, known) + _pick(sel, have, last, original, known)
            if n not in down]


def _try_nodes(egress: "_Mihomo", eg2: dict, candidates: list[str], urls: list[str], proxy: str, L: float,
               reqs: Optional[dict], deadline: float, tail: float) -> tuple[dict, list[str]]:
    """Switch own_egress's test group to each of ``candidates`` in turn and fetch ``urls`` through the test
    port, until one answers every fetch (the first passing node wins, the rest are not needed) or the
    next node (2L) and the ``tail`` would no longer fit before ``deadline``. ({node: reading}, the nodes
    left untested)."""
    readings: dict = {}
    for i, node in enumerate(candidates):
        if time.monotonic() + 2 * L + tail > deadline:
            return readings, candidates[i:]
        try:
            egress.select(eg2["group"], node)
        except Exception as exc:  # noqa: BLE001
            readings[node] = {"_switch": (None, 0.0, type(exc).__name__)}
            continue
        readings[node] = _fetch_round(urls, proxy, L, reqs)
        if _all_ok(readings[node]):
            break
    return readings, []


def _lock():
    """One sweep at a time on this machine (the job and a hand run would switch the same groups)."""
    path = where.state() / "exit-node.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    return fh


def sweep(failed: dict, deadline: float, *, why: str) -> dict:
    """Test the nodes for the sources in ``failed`` ({source: [diag failure records]}) and switch the
    proxy app's selector to the first node, in own_egress's order, that reaches all of them, before
    ``deadline`` (time.monotonic()).

    Time (all from OmniSeek's request timeout L = http.DEFAULT_TIMEOUT): one node costs at most 2L (the
    switch of the test group, bounded by L; one round of fetches, bounded by L), the check on the node in
    use the same 2L. After the nodes come at most 4L: the selector switch, the round on the default route,
    a switch back, the notice. A node is started only while now + 2L + 4L is before ``deadline``; the
    nodes left are named in the notice. So how many nodes get tested follows from the deadline and how
    long each really took, never from a count picked in advance.

    Returns a summary dict (also written to <state>/exit-node-last.json) whose ``outcome`` is one of:
    not-live, no-url, futile-known, no-probe, control-down, busy, blip, no-node, switched, rolled-back,
    switch-failed."""
    not_live = where.not_live_reason()
    if not_live:
        # a rehearsal or a test home must never switch the operator's proxy
        log.info("exit-node: skipped, this process is not the live eye (%s)", not_live)
        return {"outcome": "not-live", "why": why, "reason": not_live}
    L = _limit_s()
    tail = 4 * L
    fh = _lock()
    if fh is None:
        log.warning("exit-node: another sweep is running; this one (%s) skipped", why)
        return {"outcome": "busy", "why": why}
    try:
        res = _sweep_locked(failed, deadline, why, L, tail)
    finally:
        fh.close()
    try:
        out = where.state() / "exit-node-last.json"
        out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("exit-node: summary not written (%s)", exc)
    return res


def _sweep_locked(failed: dict, deadline: float, why: str, L: float, tail: float) -> dict:
    urls, by_host, no_url, reqs = _targets(failed)
    res: dict = {"why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "sources": sorted(failed),
                 "hosts": by_host, "no_url": no_url}
    head = f"为 {len(failed)} 个源（{why}）"
    if not urls:
        res["outcome"] = "no-url"
        _notify("出口节点 · 没测", f"{head}：都没留下可重取的网址（{', '.join(no_url)}），没测节点。")
        return res
    hosts_line = "；".join(f"{h}（{', '.join(s)}）" for h, s in by_host.items())
    if no_url:
        hosts_line += f"（没留下可重取网址、不参与的源：{', '.join(no_url)}）"
    futile = _futile_load()
    known = _futile_match(futile, set(by_host))
    if known is not None:
        # these hosts were found past the selector before: one round on the default route, and only a
        # host answering there lets the sweep go on (the batch is dropped); else no test, no switch
        if time.monotonic() + L <= deadline:
            now_read = _fetch_round(urls, None, L, reqs)
            res["default_route"] = {u: list(v) for u, v in now_read.items()}
        else:
            now_read = {}
        if not _futile_forget(futile, now_read):
            res["outcome"] = "futile-known"
            res["futile"] = known
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(known["ts"] + FUTILE_TTL_S))
            if time.time() - float(known.get("notified") or 0) >= _FUTILE_NOTICE_S:
                known["notified"] = time.time()
                _futile_save(futile)
                seen = f"默认路由上重取：{_bad(now_read)}。" if now_read else ""
                _notify("出口节点 · 没测切", f"{head}，站：{hosts_line}。这几个站按代理规则走的不是选择节点，切节点帮不上："
                        f"{known.get('at')} 切到 {known.get('node')} 后在默认路由上仍不通，记录留到 {until}。{seen}"
                        f"没测、没切（这批一天至多知会一次）。")
            else:
                log.warning("exit-node: %s are in the futile record (since %s, until %s); no test, no switch, "
                            "notice already sent today", ", ".join(by_host), known.get("at"), until)
            return res
    eg2, reason = _own_egress_probe()
    if eg2 is None:
        res["outcome"] = "no-probe"
        _notify("出口节点 · 没测", f"{head}：{reason}。要测的站：{hosts_line}")
        return res
    proxy = f"http://127.0.0.1:{eg2['port']}"
    app = egress = None
    try:
        app = _Mihomo(str(where.proxy_control()), L)
        egress = _Mihomo(eg2["sock"], L)
        try:
            sel = app.group(where.PROXY_SELECTOR)
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "control-down"
            _notify("出口节点 · 没测", f"{head}：代理软件的控制口 {app.sock} 读不到「{where.PROXY_SELECTOR}」"
                    f"（{type(exc).__name__}），没测。要测的站：{hosts_line}")
            return res
        try:
            probe_members = list(egress.group(eg2["group"]).get("all") or [])
            known = egress.proxies()
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "control-down"
            _notify("出口节点 · 没测", f"{head}：own_egress 的控制口读不到测试组 {eg2['group']}"
                    f"（{type(exc).__name__}），没测。要测的站：{hosts_line}")
            return res
        original = sel.get("now")
        res["original"] = original
        have = set(probe_members)
        if original in have and time.monotonic() + 2 * L + tail <= deadline:
            try:
                egress.select(eg2["group"], original)
                pre = _fetch_round(urls, proxy, L, reqs)
            except Exception as exc:  # noqa: BLE001
                pre = {u: (None, 0.0, type(exc).__name__) for u in urls}
            res["pre"] = {u: list(v) for u, v in pre.items()}
            if _all_ok(pre):
                res["outcome"] = "blip"
                log.warning("exit-node: %s all answer on %s through the test port: a blip, no sweep, no notice",
                            ", ".join(by_host), original)
                return res
            pre_line = f"当前节点 {original} 上重取：{_bad(pre)}"
        else:
            pre_line = (f"当前节点 {original} 不在 own_egress 的订阅里，没先测" if original not in have
                        else "时间预算不够先测当前节点")
        pool, last = _pool_and_last(eg2, known)
        # own_egress 的最后一档（免费、下载专用节点）排在全部地区组的节点之后才试：12-03 IEPL 线路整条断时只有它们通
        candidates = _candidates(sel, have, pool, last, original, known)
        res["pool"] = len(candidates)
        readings, untested = _try_nodes(egress, eg2, candidates, urls + [r for r in REFERENCES if r not in urls],
                                        proxy, L, reqs, deadline, tail)
        res["readings"] = {n: {u: list(v) for u, v in r.items()} for n, r in readings.items()}
        res["untested"] = untested
        passing = [n for n, r in readings.items() if _all_ok(r)]
        everywhere: set = set()
        if not passing:
            everywhere = _down_everywhere(urls, res.get("pre"), readings)
            if everywhere and everywhere != set(by_host):
                if res.get("pre") and _all_ok(_without(res["pre"], everywhere)):
                    res["outcome"], res["down_everywhere"] = "blip", sorted(everywhere)
                    log.warning("exit-node: %s fail on every node and the rest answer on %s: nothing to switch for, no notice",
                                ", ".join(sorted(everywhere)), original)
                    return res
                passing = [n for n, r in readings.items() if _all_ok(_without(r, everywhere))]
            else:
                everywhere = set()
        res["down_everywhere"] = sorted(everywhere)
        if everywhere:
            fixable = [u for u in urls if urlparse(u).hostname not in everywhere]
            down_line = (f"\n这几个站在测过的每个节点上都不通（站点那头，切节点帮不上），不算进挑节点："
                         + "；".join(f"{h}（{', '.join(by_host.get(h, []))}）" for h in sorted(everywhere)))
        else:
            fixable, down_line = urls, ""
        summary = _summary(readings, passing)
        left = f"；预算内没测到 {len(untested)} 个：{', '.join(untested)}" if untested else ""
        if not passing:
            res["outcome"] = "no-node"
            verdict = ("都不通：是站点那头，或只有池外、倍率高于 1 的节点才通（那要人定）" if not untested
                       else "测了的都不通，没测完，还不能断定是站点那头")
            _notify("出口节点 · 没切", f"{head}，要测的站：{hosts_line}。{pre_line}。\n"
                    f"own_egress 节点池里倍率不高于 1 的 {res['pool']} 个节点测了 {len(readings)} 个，{verdict}，"
                    f"没切（仍是 {original}）{left}。\n{summary}")
            return res
        best = passing[0]
        res["chosen"] = best
        try:
            app.select(where.PROXY_SELECTOR, best)
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "switch-failed"
            _notify("出口节点 · 没切成", f"{head}：按 own_egress 的读数排第一个全通的是 {best}，经代理软件的控制口切「{where.PROXY_SELECTOR}」没成"
                    f"（{exc}），仍是 {original}。{down_line}\n{summary}")
            return res
        after = _fetch_round(fixable, None, L, reqs)
        res["after"] = {u: list(v) for u, v in after.items()}
        _futile_forget(futile, after)
        if _all_ok(after):
            res["outcome"] = "switched"
            log.warning("exit-node: switched %s from %s to %s for %s", where.PROXY_SELECTOR, original, best,
                        ", ".join(sorted({s for h, v in by_host.items() if h not in everywhere for s in v})))
            _notify("出口节点 · 已切", f"「{where.PROXY_SELECTOR}」由 {original} 切到 {best}，{head}，"
                    f"站：{hosts_line}。{pre_line}；切完在默认路由上重取都通。{down_line}\n{summary}{left}")
            return res
        try:
            app.select(where.PROXY_SELECTOR, original)
            back = f"已切回 {original}"
        except Exception as exc:  # noqa: BLE001
            back = f"切回 {original} 没成（{exc}），现在仍是 {best}"
        res["outcome"] = "rolled-back"
        _futile_record(futile, {urlparse(u).hostname for u, v in after.items() if not _ok(v)} - {None},
                       res["at"], best, original)
        log.warning("exit-node: %s on %s still failed on the default route (%s); %s",
                    ", ".join(by_host), best, _bad(after), back)
        _notify("出口节点 · 切了没用，已切回", f"{head}：切到 {best}（经测试口全通）后在默认路由上重取仍不通：{_bad(after)}"
                f"（这些站可能按代理软件的规则走了别的组），{back}。这批站记下了，{FUTILE_TTL_S // 86400} 天内同一批再坏不再测切。\n{summary}")
        return res
    finally:
        for m in (app, egress):
            if m is not None:
                m.close()


def return_from_last(deadline: float, *, why: str) -> dict:
    """When the proxy app's selector is on a node of own_egress's last-resort group (state.json
    ``last_group`` less the region groups' members: the free and download-only nodes), test the pool
    nodes (``_pick``: in the selector and own_egress's test group, billing rate not above 1, own_egress's
    order) on the four REFERENCES through the test port and switch the selector to the first passing
    one, checked as step 4 of ``sweep``: the REFERENCES fetched again on the default route, anything
    failing switches back to the node it was on. A switch, a switch back or a switch that failed sends
    one notice; a check with nothing to do or no passing node sends none (it runs every health run).
    Same lock and same time rule as ``sweep`` (a node is started only while 2L + 4L still fit before
    ``deadline``).

    Returns a summary dict (also written to <state>/exit-node-return.json) whose ``outcome`` is one of:
    not-live, busy, no-probe, control-down, not-last, no-node, switched, rolled-back, switch-failed."""
    not_live = where.not_live_reason()
    if not_live:
        return {"outcome": "not-live", "why": why, "reason": not_live}
    L = _limit_s()
    fh = _lock()
    if fh is None:
        log.warning("exit-node: a sweep is running; the return check (%s) skipped", why)
        return {"outcome": "busy", "why": why}
    try:
        res = _return_locked(deadline, why, L, 4 * L)
    finally:
        fh.close()
    try:
        (where.state() / "exit-node-return.json").write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                                             encoding="utf-8")
    except OSError as exc:
        log.warning("exit-node: return summary not written (%s)", exc)
    return res


def note_return_after_switch(swept: dict, *, why: str) -> None:
    """A health run whose sweep just switched skips the return check (its pick was tested just now). Write that
    to exit-node-return.json too, so the record says what every run did: on 12-08 two runs in a row switched
    (21:55 and 03:52), the record stayed at 12-07 15:52 and the standby check read the way back as broken."""
    res = {"outcome": "after-switch", "why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
           "chosen": swept.get("chosen")}
    try:
        (where.state() / "exit-node-return.json").write_text(json.dumps(res, ensure_ascii=False, indent=1),
                                                             encoding="utf-8")
    except OSError as exc:
        log.warning("exit-node: return summary not written (%s)", exc)


def _return_locked(deadline: float, why: str, L: float, tail: float, on: Optional[str] = None,
                   commit: bool = True) -> dict:
    """The return check under the lock. Two knobs for one call only, both off for ``return_from_last``:
    ``on`` reads the selector as if it were on that node (the standby drill passes the last-resort node it
    just picked); ``commit=False`` stops before anything moves: the pick is only reported (outcome
    ``would-switch``), the selector is not switched, no notice is sent. ``main_up`` records whether
    own_egress's own fallback group was on the airport at the time (``_main_up``): a check that found no
    node while the airport was up is the one that cannot return."""
    res: dict = {"why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    eg2, reason = _own_egress_probe()
    if eg2 is None or not eg2.get("last"):
        res["outcome"] = "no-probe"
        res["reason"] = reason or "own_egress 的 state.json 里没有最后一档 last_group"
        return res
    app = egress = None
    try:
        try:
            app = _Mihomo(str(where.proxy_control()), L)
            egress = _Mihomo(eg2["sock"], L)
            sel = app.group(where.PROXY_SELECTOR)
            have = set(egress.group(eg2["group"]).get("all") or [])
            known = egress.proxies()
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "control-down"
            res["reason"] = type(exc).__name__
            log.warning("exit-node: return check could not read the control sockets (%s)", type(exc).__name__)
            return res
        res["main_up"] = _main_up(egress, eg2)
        original = on or sel.get("now")
        res["original"] = original
        if on:
            res["assumed"] = True
        pool, last = _pool_and_last(eg2, known)
        if original not in last:
            res["outcome"] = "not-last"
            return res
        candidates = _pick(sel, have, pool, original, known)
        res["pool"] = len(candidates)
        refs = list(REFERENCES)
        readings, untested = _try_nodes(egress, eg2, candidates, refs, f"http://127.0.0.1:{eg2['port']}",
                                        L, None, deadline, tail)
        res["readings"] = {n: {u: list(v) for u, v in r.items()} for n, r in readings.items()}
        res["untested"] = untested
        passing = [n for n, r in readings.items() if _all_ok(r)]
        # a reference that failed on every node read is the site's own outage, as in the sweep: it must not
        # keep the selector on the last resort (12-06 16:10, zenodo.org timed out on all ten pool nodes and
        # the standby drill found no way back)
        everywhere: set = set()
        if not passing:
            everywhere = _down_everywhere(refs, None, readings)
            if everywhere and everywhere != {urlparse(u).hostname for u in refs}:
                passing = [n for n, r in readings.items() if _all_ok(_without(r, everywhere))]
            else:
                everywhere = set()
        res["down_everywhere"] = sorted(everywhere)
        if not passing:
            res["outcome"] = "no-node"
            if commit:
                log.warning("exit-node: %s is on the last-resort node %s; none of %d pool nodes tested (of %d) "
                            "answers the references yet", where.PROXY_SELECTOR, original, len(readings), len(candidates))
            return res
        best = passing[0]
        res["chosen"] = best
        if not commit:
            res["outcome"] = "would-switch"
            return res
        summary = _summary(readings, passing)
        if everywhere:
            summary += "\n这几个参考站在测过的每个节点上都不通（站点那头），不算进挑节点：" + "、".join(sorted(everywhere))
        head = f"「{where.PROXY_SELECTOR}」停在最后一档（免费、下载专用节点）的 {original}，{why}后核对"
        try:
            app.select(where.PROXY_SELECTOR, best)
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "switch-failed"
            _notify("出口节点 · 没换回", f"{head}：own_egress 节点池里按它的次序第一个过参考地址的是 {best}，"
                    f"经代理软件的控制口切没成（{exc}），仍是 {original}。\n{summary}")
            return res
        after = _fetch_round(refs, None, L)
        res["after"] = {u: list(v) for u, v in after.items()}
        if _all_ok(_without(after, everywhere)):
            res["outcome"] = "switched"
            log.warning("exit-node: switched %s back from the last-resort node %s to %s",
                        where.PROXY_SELECTOR, original, best)
            _notify("出口节点 · 已换回", f"{head}，节点池里的 {best} 经测试口参考地址全通，已切过去；"
                    f"切完在默认路由上重取参考地址都通。\n{summary}")
            return res
        try:
            app.select(where.PROXY_SELECTOR, original)
            back = f"已切回 {original}"
        except Exception as exc:  # noqa: BLE001
            back = f"切回 {original} 没成（{exc}），现在仍是 {best}"
        res["outcome"] = "rolled-back"
        log.warning("exit-node: return to %s failed on the default route (%s); %s", best, _bad(after), back)
        _notify("出口节点 · 换回没用，已切回", f"{head}：切到 {best}（经测试口参考地址全通）后在默认路由上重取仍不通："
                f"{_bad(after)}，{back}。下一轮体检再试。\n{summary}")
        return res
    finally:
        for m in (app, egress):
            if m is not None:
                m.close()


# The standby drill (``standby_drill``). One small address: the drill checks that the selection finds the
# last resort and comes back, not whether sites answer (that is the references' job in a real sweep);
# GitHub's zen answers one line, and it is the address own_egress's own health checks use.
DRILL_URL = "https://api.github.com/zen"
DRILL_FILE = "exit-node-standby.json"


def _measured(url: str, proxy: str, L: float) -> dict:
    """One GET through ``proxy`` with OmniSeek's User-Agent, read to the end: status, the bytes of the
    request and of the answer as sent on the wire before TLS (request line and headers; status line,
    headers and body), seconds."""
    t0 = time.monotonic()
    try:
        with httpx.Client(proxy=proxy, trust_env=False, timeout=L,
                          limits=httpx.Limits(max_keepalive_connections=0)) as c:
            r = c.get(url, headers={"User-Agent": _user_agent(url)})
            body = len(r.content)
            head = sum(len(k) + len(v) + 4 for k, v in r.headers.raw) + len(r.reason_phrase or "") + 15
            sent = sum(len(k) + len(v) + 4 for k, v in r.request.headers.raw) + len(url) + 16
            return {"status": r.status_code, "bytes_out": sent, "bytes_in": head + body,
                    "secs": round(time.monotonic() - t0, 3)}
    except Exception as exc:  # noqa: BLE001 -- a failure is a reading
        return {"status": None, "error": type(exc).__name__, "secs": round(time.monotonic() - t0, 3)}


def standby_drill(deadline: float, *, why: str) -> dict:
    """While the airport is up, walk the selection a sweep would make with the whole pool broken, and
    the way back, without moving the proxy app's selector (2026-12-03: the pick on a last-resort node
    stayed there after the outage, 0ada15f0c; nothing walked that path while the line was up).

      1. The sweep's order with every pool node treated as failing for this call only
         (``_candidates(..., down=pool)``): the last-resort nodes in the selector, billing rate not above
         1, own_egress's order. ``_try_nodes`` switches own_egress's test group to each and fetches DRILL_URL
         through the test port; the first answering is the pick. One more GET through it, read to the
         end, gives the bytes and seconds (``_measured``).
      2. The way back: the return check as if the selector were on that pick, not committed
         (``_return_locked(..., on=pick, commit=False)``): the pool node it would switch to.
    Nothing but own_egress's test group moves (no traffic but ours goes through it). Runs only when the
    selector is on a pool node and own_egress's fallback is on the airport; under the sweep lock.

    Returns a summary dict (also written to <state>/exit-node-standby.json, which the scheduled standby check
    reads) whose ``outcome`` is one of: not-live, busy, no-probe, control-down,
    on-last, main-down, no-time, no-standby, walk-failed, no-return, passed. Unless not-live or busy, it
    also carries ``backup_route``: OmniSeek's airport-down backup route walked after it
    (eye.backup_route.drill, its own ``outcome``)."""
    not_live = where.not_live_reason()
    if not_live:
        return {"outcome": "not-live", "why": why, "reason": not_live}
    L = _limit_s()
    fh = _lock()
    if fh is None:
        log.warning("exit-node: a sweep is running; the standby drill (%s) skipped", why)
        return {"outcome": "busy", "why": why}
    try:
        res = _drill_locked(deadline, why, L)
    finally:
        fh.close()
    # OmniSeek's airport-down backup route (eye.backup_route.drill): its own judgment and walk, nothing shared moves
    try:
        from omniseek.core import backup_route
        res["backup_route"] = backup_route.drill(L, deadline)
    except Exception as exc:  # noqa: BLE001 -- a drill that cannot start is a reading
        res["backup_route"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "outcome": "error",
                               "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
    try:
        (where.state() / DRILL_FILE).write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("exit-node: standby drill summary not written (%s)", exc)
    return res


def _drill_locked(deadline: float, why: str, L: float) -> dict:
    res: dict = {"why": why, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "url": DRILL_URL}
    eg2, reason = _own_egress_probe()
    if eg2 is None or not eg2.get("last"):
        res["outcome"] = "no-probe"
        res["reason"] = reason or "own_egress 的 state.json 里没有最后一档 last_group"
        return res
    app = egress = None
    try:
        try:
            app = _Mihomo(str(where.proxy_control()), L)
            egress = _Mihomo(eg2["sock"], L)
            sel = app.group(where.PROXY_SELECTOR)
            have = set(egress.group(eg2["group"]).get("all") or [])
            known = egress.proxies()
        except Exception as exc:  # noqa: BLE001
            res["outcome"] = "control-down"
            res["reason"] = type(exc).__name__
            return res
        original = sel.get("now")
        res["original"] = original
        pool, last = _pool_and_last(eg2, known)
        if original in last:
            res["outcome"] = "on-last"
            return res
        res["main_up"] = _main_up(egress, eg2)
        if not res["main_up"]:
            res["outcome"] = "main-down"
            return res
        candidates = _candidates(sel, have, pool, last, None, known, down=frozenset(pool))
        res["candidates"] = candidates
        proxy = f"http://127.0.0.1:{eg2['port']}"
        readings, untested = _try_nodes(egress, eg2, candidates, [DRILL_URL], proxy, L, None, deadline, 3 * L)
        res["readings"] = {n: {u: list(v) for u, v in r.items()} for n, r in readings.items()}
        res["untested"] = untested
        passing = [n for n, r in readings.items() if _all_ok(r)]
        if not passing:
            res["outcome"] = "no-time" if untested and not readings else "no-standby"
            return res
        pick = passing[0]
        res["pick"] = pick
        res["walk"] = _measured(DRILL_URL, proxy, L)
        if res["walk"].get("status") is None:
            res["outcome"] = "walk-failed"
            return res
        back = _return_locked(deadline, why, L, 0.0, on=pick, commit=False)
        res["back"] = {k: back.get(k) for k in ("outcome", "chosen", "pool", "untested", "reason", "down_everywhere")}
        if back.get("outcome") == "would-switch":
            res["outcome"] = "passed"
        elif back.get("outcome") == "no-node" and back.get("untested") and not back.get("readings"):
            res["outcome"] = "no-time"
        else:
            res["outcome"] = "no-return"
        return res
    finally:
        for m in (app, egress):
            if m is not None:
                m.close()


# the batches of hosts a switch did not help. One small file in OmniSeek's
# state directory, read and written only under the sweep lock.
_FUTILE_FILE = "exit-node-futile.json"
# How long a batch is trusted: 7 days, PROVISIONAL. Basis: the proxy app's rules are the operator's and are
# not changed by anything here; a week without a rule change is the
# usual case, so within it a host the rules send past the selector stays there. Past it the next sweep for
# those hosts tests and switches again, which re-checks the record itself (a rule change in between shows
# as a switch that helps). Recalibrate from the outcomes in exit-node-last.json and the notices: if the
# sweeps after expiry keep ending rolled-back for the same hosts, lengthen it; if a rule change inside the
# week ever left a fixable host unswitched, shorten it. Recheck by 2026-12-06.
FUTILE_TTL_S = 7 * 86400
_FUTILE_NOTICE_S = 86400  # one notice per batch a day: the health job runs every 6 hours


def _futile_path() -> Path:
    return where.state() / _FUTILE_FILE


def _futile_load() -> list[dict]:
    """The batches still inside FUTILE_TTL_S; an unreadable file reads as none."""
    try:
        data = json.loads(_futile_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    now = time.time()
    out = []
    for b in (data.get("batches") if isinstance(data, dict) else None) or ():
        if (isinstance(b, dict) and isinstance(b.get("hosts"), list) and b["hosts"]
                and isinstance(b.get("ts"), (int, float)) and now - b["ts"] < FUTILE_TTL_S):
            out.append(b)
    return out


def _futile_save(batches: list[dict]) -> None:
    try:
        path = _futile_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"batches": batches}, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError as exc:
        log.warning("exit-node: futile record not written (%s)", exc)


def _futile_match(batches: list[dict], hosts: set) -> Optional[dict]:
    """The first batch holding every one of ``hosts``, or None."""
    return next((b for b in batches if hosts and hosts <= set(b["hosts"])), None)


def _futile_forget(batches: list[dict], reading: dict) -> list[str]:
    """Drop the batches with a host that answered in ``reading`` (a round on the default route). Returns
    the hosts of the batches dropped; writes the file only when one was."""
    answered = {urlparse(u).hostname for u, v in reading.items() if _ok(v)}
    gone = [b for b in batches if answered & set(b["hosts"])]
    if gone:
        batches[:] = [b for b in batches if b not in gone]
        _futile_save(batches)
        log.warning("exit-node: %s answered on the default route; futile record dropped for %s",
                    ", ".join(sorted(h for h in answered if h)), ", ".join(h for b in gone for h in b["hosts"]))
    return [h for b in gone for h in b["hosts"]]


def _futile_record(batches: list[dict], hosts: set, at: str, node: str, original: Optional[str]) -> None:
    """Remember the hosts a switch to ``node`` did not help; replaces an older batch of the same hosts.
    The rolled-back notice just sent counts as that batch's notice of the day."""
    now = time.time()
    batches[:] = [b for b in batches if set(b["hosts"]) != hosts]
    batches.append({"hosts": sorted(hosts), "ts": now, "at": at, "node": node, "original": original,
                    "notified": now})
    _futile_save(batches)


def _summary(readings: dict, passing: list) -> str:
    """Each tested node's reading, one line: the passing one first with its total time, then the failing
    ones with what failed."""
    lines = [f"- {n}：全通 {_total_s(readings[n]):.1f}s" for n in passing]
    lines += [f"- {n}：{_bad(r)}" for n, r in readings.items() if n not in passing]
    return "各节点读数：\n" + "\n".join(lines) if lines else "没有节点读数。"


def sweep_for(names: list[str], deadline: Optional[float] = None) -> dict:
    """The hand entry (``main``; from a thread with a bound portal): probe the named sources once (the
    source-health probe, tapped), take the
    addresses they failed on (a degraded bundle's dead feeds count too) and run ``sweep``. The deadline
    defaults to the source-health job's budget from now, so a hand run is bounded like the job's."""
    from omniseek.core import fetcher, infra_jobs
    from omniseek.server import load_sources
    load_sources()
    failed: dict = {}
    report: dict = {}
    for n in names:
        a = fetcher.get_adapter(n)
        if a is None:
            report[n] = "没有这个源"
            continue
        noted: dict = {}
        ok, msg, _done = infra_jobs._probe_tapped(n, a, noted)
        report[n] = f"{ok}: {msg[:120]}"
        if failed_urls(noted.get(n)):
            failed[n] = noted[n]
    if not failed:
        return {"outcome": "nothing-failed", "probes": report}
    if deadline is None:
        deadline = time.monotonic() + infra_jobs.HEALTH_BUDGET_S
    res = sweep(failed, deadline, why="手动：" + ", ".join(names))
    res["probes"] = report
    return res


def main(argv: Optional[list] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--standby"]:
        # the standby drill by hand (it also writes <state>/exit-node-standby.json, which the scheduled checks read)
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        res = standby_drill(time.monotonic() + 15 * _limit_s(), why="手跑")
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res.get("outcome") == "passed" and (res.get("backup_route") or {}).get("outcome") == "passed" else 1
    if not args or any(a.startswith("-") for a in args):
        print("usage: python -m omniseek.core.exit_node <source> [<source> ...] | --standby", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from omniseek.core import portal
    # a process of its own has no service loop: the probes reach the sources through this one
    res = portal.run_standalone(sweep_for, args)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0 if res.get("outcome") in ("switched", "blip", "no-node", "futile-known") else 1


if __name__ == "__main__":
    raise SystemExit(main())

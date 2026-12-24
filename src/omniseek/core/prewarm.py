"""Cache pre-warmer for the QUERY-INDEPENDENT slow sources — driven by the in-service warmer
thread (omniseek.serve_http) and, for a manual one-shot, by ``python -m omniseek.core.prewarm``.

Keeps sources whose EXPENSIVE fetch is cached independently of the query/limit hot, so a broad
search (for ANY query) hits warm cache instead of paying their live cost under the 78-source
fan-out. Only sources whose cache key excludes the query qualify (warming once helps every query):
  - researcher_watch / ai_residencies / overseas_ai_jobs  (the original three)
  - all org_watch labs  (key = org name + affiliations, 6h TTL — discovered by isinstance, so
    adding a lab to org_watch.json is auto-warmed)
  - gter  (its three section lists, one request per 10 s by the site's Crawl-delay)
  - iacr_eprint  (its own ``awarm``: the archive's daily listing and OAI-PMH harvest)
  - ircc_ee_rounds  (key = "rounds|v1", query-independent; a CDP-nav source whose ONLY warmable
    form this is — it leaves the cold walled critical path; canada.ca, no account)
  - zhihu_users  (after the per-handle refactor its expensive CDP nav is cached per-handle,
    query-independent, so the warmer keeps each tracked researcher's posts hot — note: this is a
    LOGGED-IN zhihu access on the warm cadence, low-rate + human-plausible, same kind as the
    watchtower's periodic CDP probes)

REFRESH-IF-NEAR-EXPIRY: each warm uses a cache REFRESH MARGIN, not a blanket
fresh=True. fresh=True FORCE-bypasses the cache, so it re-paid the full live cost EVERY 30-min
cycle on data whose TTL is 2h to 6h: researcher_watch + the ~39 org_watch labs are OpenAlex-
backed, so the warmer self-generated ~72 OpenAlex calls/cycle x 48 cycles/day ~= 3,456 calls/day
(~35% of the free daily budget) to re-warm data that changes every 6h. A ~12x over-refresh. Now
the warm sets cache.set_refresh_margin(REFRESH_MARGIN_S): the adapter's OWN cache.get(key) calls
return the still-warm value untouched and refetch (rewriting the cache) ONLY a key that is missing
or within the margin of expiry. The margin >= the warm interval, so a key that would lapse before
the next cycle is refreshed THIS cycle (caches stay hot), but a comfortably-warm key costs zero
live work. So a 6h-TTL source is refetched roughly once per TTL (~11 cycles) instead of every
cycle: ~11x fewer warm OpenAlex calls, same hot caches. The check targets the EXACT keys the warm
fetch would write (per-PI for researcher_watch, per-affiliation for org_watch, per-source for the
rest), because it happens inside the same get() the adapter already calls. Still purely additive:
it changes no result, only whether a later broad pays the live cost.

WHY deadline_s=None on the warm fetch: the warmer is a background daemon whose job is to pay slow
costs off the critical path, so no per-call backstop cuts a slow source short; each source keeps its
own internal timeouts + the per-source try/except below, and warm_loop wraps the whole cycle. (The fetch runs on the service
loop through omniseek.core.portal, which carries this thread's whole context, the refresh margin and the
initiator included, into the coroutine.)

WHY in-service: the standalone launchd cron (eye-prewarm) was observed
to fire only ONCE at load and never on its 30-min StartInterval (runs=1 after 14.5h), so the
warmed caches silently expired (6h TTL) and Lever B's speedup evaporated in production. Tying the
warmer to the always-on eye-http service (a daemon thread) makes it fire reliably. (That dead plist
for that eye-prewarm cron was never installed on the service host and has since been REMOVED from the repo
2026-06-16; the in-service daemon is the sole AUTOMATIC warmer. The standalone warm CLI moved INTO
this module's ``__main__`` in the rebuild -- ``python -m omniseek.core.prewarm`` -- so the manual
one-shot lives beside the loop it warms, with no extra script to keep in sync.)
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger(__name__)

# Graceful-shutdown stop Event: set on ASGI-lifespan shutdown so a stop wakes this loop out of its
# interval wait immediately (see omniseek.core.lifecycle). Additive: the loop behaves identically until
# this is set, which only happens on shutdown.
_STOP = threading.Event()

# prewarm is best-effort: a warm that fails just leaves that cache cold, and the live query path
# then handles the source exactly as if it never warmed. The WARNING chatter a warm provokes (most
# visibly on a FRESH no-contact-email install, where the OpenAlex-backed sources hit the polite pool
# unauthenticated and the breaker opens) is noise, not signal. It is NOT silenced here per-subsystem
# (that proved fragile — see _lograte): the general per-logger rate-limit filter installed on the
# root handler at startup caps this and every other warning storm at one place, thread-agnostic.
_BASE = ["researcher_watch", "ai_residencies", "overseas_ai_jobs", "gter",
         "iacr_eprint", "ircc_ee_rounds", "zhihu_users"]
WARM_INTERVAL_S = 1800  # 30 min — well under every warmed source's TTL (2h/3h/6h)

# Cache refresh margin: a warm refetches a source's cache key ONLY when it is missing or expires
# within this many seconds (else it is served from cache, ZERO live cost). Set >= WARM_INTERVAL_S
# (plus slack for the warm pass's own duration + scheduling jitter) so any key that would lapse
# before the NEXT cycle is refreshed THIS cycle: caches never go cold, yet a comfortably-warm key
# is left untouched. With a 6h TTL this turns ~every-cycle refetch into ~once-per-TTL (~11 cycles),
# i.e. ~11x fewer warm OpenAlex calls (fresh=True, a full bypass every cycle, would over-refresh the
# OpenAlex-backed sources, researcher_watch + the org_watch labs, about 12x).
REFRESH_MARGIN_S = WARM_INTERVAL_S + 300


def warm_list() -> list[str]:
    """Static base + every org_watch lab (isinstance-discovered → zero maintenance on add), of what this
    deployment may read unasked (fetcher.unasked)."""
    from omniseek.core import fetcher
    from omniseek.core.sources.api.org_watch_source import _OrgWatchAdapter
    org_watch = sorted(n for n in fetcher.all_adapter_names()
                       if isinstance(fetcher.get_adapter(n), _OrgWatchAdapter))
    return fetcher.unasked(_BASE + org_watch)


def warm_sources() -> tuple[int, int]:
    """Warm every source in warm_list() (its own ``awarm`` when it has one, else an empty query → the
    query-independent fetch). Refresh-if-near-expiry: a cache.set_refresh_margin(REFRESH_MARGIN_S) makes each adapter's own cache.get
    refetch (and rewrite) ONLY a key that is missing or within the margin of expiry, while a still-
    warm key is served from cache at zero live cost. Run with deadline_s=None (no per-call limit, see
    the module docstring); the margin rides into each fetch with this thread's context. Returns (warmed,
    total). One bad source never blocks the rest. Called from a thread: each fetch runs on the loop
    the portal is bound to (the service's, or the CLI's own via portal.run_standalone)."""
    from omniseek.core import _guard, cache, fetcher, portal
    srcs = warm_list()
    failures = 0
    cache.set_refresh_margin(REFRESH_MARGIN_S)
    try:
        for src in srcs:
            t0 = time.monotonic()
            try:
                warm = getattr(fetcher.get_adapter(src), "awarm", None)
                with _guard.initiator("prewarm"):   # a gate refusal names who asked
                    n = portal.run(warm) if warm else len(
                        portal.run(fetcher.afetch_one, src, "", limit=200, deadline_s=None))
                log.info("prewarm %s: %d docs in %.1fs", src, n, time.monotonic() - t0)
            except Exception as exc:  # noqa: BLE001 — one bad source never blocks the rest
                failures += 1
                log.warning("prewarm %s FAILED in %.1fs: %s", src, time.monotonic() - t0, exc)
    finally:
        cache.set_refresh_margin(0)  # never leak the margin into a later request on this thread
    return len(srcs) - failures, len(srcs)


def warm_loop(interval_s: float = WARM_INTERVAL_S) -> None:
    """Forever: warm on entry (kills the cold-herd right after a service (re)start) then every
    ``interval_s``. Designed to run as a daemon thread inside the always-on eye-http service.

    Registers itself so a graceful shutdown can drain it, and waits on _STOP instead of sleeping
    so a stop wakes it out of the interval immediately. Purely additive: identical until _STOP is
    set (only on shutdown)."""
    from omniseek.core import lifecycle
    lifecycle.register_loop("cache-warmer", _STOP, threading.current_thread())
    while not _STOP.is_set():
        try:
            ok, total = warm_sources()
            log.info("prewarm cycle: %d/%d warmed", ok, total)
        except Exception as exc:  # noqa: BLE001 — never let the warmer thread die
            log.warning("prewarm cycle errored: %s", exc)
        _STOP.wait(interval_s)


def _main() -> int:
    """Manual one-shot warm (``python -m omniseek.core.prewarm``) — the manual warm CLI, folded in
    here in the rebuild. The PRODUCTION warmer is the in-service daemon (serve_http starts
    warm_loop); this is for a MANUAL warm right after a deploy, before the service's first cycle
    completes. Boots the registry the same way the service does (adapters self-register on import),
    warms once, and reports how many sources warmed. Exit: 0 all warmed / 1 some failed / 2 import."""
    import logging
    from datetime import datetime
    logging.basicConfig(level=logging.INFO, format="  %(message)s")
    print(f"[{datetime.now().isoformat(timespec='seconds')}] eye prewarm (manual) starting")
    try:
        from omniseek.server import load_sources
        load_sources()
    except Exception as exc:  # noqa: BLE001
        print(f"  FATAL import: {exc}")
        return 2
    from omniseek.core import portal
    ok, total = portal.run_standalone(warm_sources)   # this process's one loop (no service loop here)
    print(f"  done. {ok}/{total} warmed")
    return 0 if ok == total else 1


if __name__ == "__main__":
    import sys
    sys.exit(_main())

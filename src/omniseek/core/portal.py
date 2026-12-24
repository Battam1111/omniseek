"""The ONE bridge from a thread into OmniSeek's event loop.

Async migration step two. The fetch core is async; the callers that still run on a THREAD (the
in-service background loops: cache warmer, recall ingest, the job scheduler's sensor tick; a sync
tool body on an AnyIO worker thread; a source's one sync entry) reach it through
``run()`` here, and nowhere else. It is anyio's own ``from_thread.run`` with the event-loop token the
service captured ONCE at lifespan startup (``bind()``, called from serve_http's lifespan), so:

  - the coroutine runs on the service's one loop (no second loop per call, no ``asyncio.run`` in a
    background thread);
  - the calling thread's WHOLE contextvars.Context is carried into the coroutine (anyio runs the
    hand-off inside ``copy_context()``), so every fetch contextvar (fresh / cache_only / refresh
    margin / diag trace / deadline / initiator / flight scope / filter upstream / probe ledger ...)
    arrives as the caller set it, with no hand-kept list that a new variable could be missing from;
  - an AnyIO worker thread (a tool body under ``anyio.to_thread.run_sync``) needs no token at all
    (anyio knows its loop), so the stdio server, which has no lifespan of ours, works unchanged.

Failure is loud, never silent: a plain thread with no bound token raises ``anyio.NoEventLoopError``;
a loop that has finished raises ``anyio.RunFinishedError``; calling from a thread that is itself
running an event loop raises RuntimeError (blocking there would deadlock that loop).

A standalone process (a CLI such as ``python -m omniseek.core.prewarm``) has no service loop: it uses
``run_standalone()``, which starts that process's one loop, binds the bridge to it for the duration,
and runs the sync body on a worker thread.
"""

from __future__ import annotations

import asyncio
import functools
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

import anyio
import anyio.from_thread
import anyio.lowlevel
import anyio.to_process
import anyio.to_thread

# The service loop's token, captured once by bind() at lifespan startup. None until then (and in a
# process that never binds: the stdio server, a test): an AnyIO worker thread then uses its own loop.
_token: Optional[anyio.lowlevel.EventLoopToken] = None

# --- The offload lanes (the reverse bridge: loop -> elsewhere) -----------
# PROCESS lane = run_cpu() below: CPU work whose input is already in memory (parse, score, convert)
# runs in a worker PROCESS, never on a thread of this one. A thread doing pure Python here shares the
# one GIL with the loop thread, and the loop, to get the GIL back, may wait a whole switch interval
# (5 ms) at every hand-off (the convoy, bpo-7946): a handful of parse threads kept the loop answering
# hundreds of ms late, measured live 11-03 and in a replay. A worker
# process has its own GIL. What crosses is pickled (the function by its module path, the arguments,
# the result), so the function must be module-level and its arguments plain data; pickling runs on the
# loop, so send what the work reads, not whole objects. A worker that dies fails that one call loudly
# (anyio.BrokenWorkerProcess, recorded like any source error); nothing falls back to a thread.
# IO lane = IO_LANE: everything that WAITS (network, disk, DNS, subprocess, CDP, a lock, the loop via
# run() above) and every tool body; it passes limiter=IO_LANE explicitly. A waiting thread holds the
# GIL only between waits, so the ceiling stays 256.
# Mixed (a legacy sync source's whole .search: waits on the network AND parses) stays on
# fetcher._LEGACY_LIMITER.
# PROC_LANE_TOKENS = 4, measured 2026-12-08 against 8 and 10 (the host's core count). History: 2 on 11-04
# (a replay where 2 and 4 both met the loop-lag criteria; 2 for 0.35 GB less memory);
# 4 on 12-01 from the week's 59 "process lane: no start
# before the caller's deadline" lines, with
# no A/B of the value itself. The 12-08 measurement: 6 broad searches at once (fetcher.asearch_ranked,
# canary.isolate's fake home on a clone of the live cache, fresh queries every round), 8 rounds (4 in
# a cold process, 4 after one warm-up sweep), each value twice per round on the same queries.
#   Refused parses per 6-query burst, mean: 4 -> 133.5, 8 -> 135.2, 10 -> 112.1. Paired per round, 8 - 4
#   = +1.7 and 10 - 4 = -21.4 (t = -1.70, n = 8, p about 0.13), inside the same-value rerun spread
#   (|run1 - run2| median 26.5, max 89). Fan-out seconds and the machine's 1-minute load (peak per run 3.3
#   to 9.6, mean 4.8 / 4.5 / 4.6) stayed inside their rerun spreads; documents before ranking were
#   4255 / 4220 / 4463 (warm), 10 - 4 inside the spread in 3 rounds of 4. Lane calls completed per burst
#   (warm) 78 / 86 / 105, 10 - 4 = +36, -28, +89, +8 against a rerun spread up to 68. What grew
#   for sure: the workers' RSS, 387 / 620 / 757 MB (warm), and the slot hold time summed over a burst,
#   42 / 85 / 104 s: 2.5 times the slots bought at most a third more finished calls.
#   Most refusals (90 to 96%, 3 runs with call tracing) were rss bundles' BM25 (_rss._pair_scores).
#   The rest of the refusals arrive after the caller's deadline has already passed (waited 0.0s), which
#   no value changes. The live service with 4, 12-02 to 12-08 (eye log): 45 refusals, 2 to 9 a day;
#   37 waited 0.0s, 4 waited 1 s or more.
# Rechecked 2026-12-08 evening, same driver plus a watchdog on the loop thread, gc.callbacks and a timer
# on every BM25 run on the loop. Shipping the bundle text was not the limit: scoring a bundle from its
# cache file instead (0 MB shipped against 129 MB a burst) moved neither the refusals nor the loop's p99
# lag (the pickle cost the loop about 2 ms a query), and was withdrawn. What held the loop was BM25 run
# ON it (normalize.keyword_score_filter in _bulk_funding and overseas_ai_jobs, cordis_eu alone 3576
# documents, 0.34 s of CPU) and full collections. With those two filters through aparse
# (normalize.akeyword_score_filter), 4 rounds, old and new code twice each per round (old, new, new, old):
# lane refusals per burst 130.5 / 156.5 / 167 / 117.5 -> 78 / 39.5 / 94.5 / 117 (paired mean -60.6,
# t = -2.51, n = 4; same-code rerun spread median 11, max 122), lane calls completed +84, loop p99 lag
# 3.9 / 2.3 / 2.4 / 1.9 s -> 1.9 / 1.6 / 1.8 / 2.0 s, BM25 on the loop 4.6 to 7.3 s -> 2.1 to 3.8 s a
# burst, documents before ranking +762; peak RSS of this process +480 MB and of the workers +160 MB
# (the main one follows the lane calls completed, r = 0.76 over 16 runs: OmniSeek now answers with the
# rss sources it used to drop). Full (generation 2) collections: 9 to 11.5 a burst before, 7.5 to 9.5
# after, 2.4 to 3.9 s of pause either way, 0.3 to 1.5 s the longest. Then, on that code, 8 slots against
# 4 (3 rounds, 4, 8, 8, 4): refusals -32.5 / -59 / -53 (rerun spread median 44, max 169), completed
# +35 / +60 / +53 (spread median 42), loop p99 lag unchanged (-143 / +164 / +373 ms), against the
# workers' RSS +382 / +388 / +402 MB and the slot hold time summed over a burst about twice (40 to 48 s
# -> 75 to 83 s). A gain inside the noise for a sure 0.4 GB: 4 stays.
# Recheck when the loop stops stalling (the BM25 still run on it: org_watch, epoch_ai_models, scrape
# _base._rank, news_scraper, hk_universities; the full collections) or when the live log shows refusals
# that waited for a slot: then measure larger values again.
PROC_LANE_TOKENS = 4
PROC_LANE = anyio.CapacityLimiter(PROC_LANE_TOKENS)
# anyio's to_process pickles a call's arguments BEFORE it waits for its limiter, so every call queued
# behind the lane's slots held a second, pickled copy of its input (a parse call: the whole answer
# body) for as long as it waited. run_cpu takes a PROC_LANE slot first and only
# then hands the call to to_process, under this inner limiter of the same size, which therefore never
# makes anyone wait: what waits is the call, not its pickle.
_PROC_SLOTS = anyio.CapacityLimiter(PROC_LANE_TOKENS)
# BULK lane = run_bulk() below: a whole published file (7 to 35 MB of a funding agency's grants, read once a
# month) takes a parser seconds to tens of seconds. On the loop it stood everything still (one 12 MB
# spreadsheet: 15.6 s in one piece, out of a new user's first search of 40 s on a Windows laptop,
# 2026-12-24); in the process lane two of them would leave half the lane for every other parse of that
# search. So they take turns in one worker beside it.
BULK_LANE = anyio.CapacityLimiter(1)
# The process lane's worker pids, each reported by the worker itself with every result (_tagged), so the
# memory guard counts the workers' footprint with OmniSeek's own (eye.memguard.lane_pids, which drops a
# pid that ended). Added to on the loop, read on the guard's thread.
LANE_PIDS: set = set()
IO_LANE_TOKENS = 256
IO_LANE = anyio.CapacityLimiter(IO_LANE_TOKENS)
# CACHE lane: the first read of a source call, its own cached answer (cache.aget_docs and aget_once). Every
# source of a broad search starts with one, all in the same instant, so on the IO lane each got a thread of
# its own, and the loop stands still until a new thread has run its first lines. The reads themselves
# are parsing (they hold the GIL), so more threads do not finish them sooner. Measured 2026-12-24, 170 reads
# at once, the longest the loop stood still with 256 / 32 / 16 / 8 / 4 threads and how long all 170 took:
#   a Mac (cached answers there):       0.25 to 0.27 / 0.08 to 0.10 / 0.05 to 0.07 / 0.03 / 0.03 to 0.05 s, all 0.24 s
#   a busy Windows laptop (the same):   2.0 to 3.0 / 0.5 to 0.6 / 0.4 to 0.6 / 0.2 / 0.2 s, all 2.1 to 3.5 s
#   that laptop, nothing cached:        0.72 / 0.02 / 0.01 / 0.01 / 0.02 s, all 0.73 / 0.05 / 0.07 / 0.06 / 0.18 s
# 8: as still as 4 where there is something to read, and three times as fast where there is not.
CACHE_LANE_TOKENS = 8
CACHE_LANE = anyio.CapacityLimiter(CACHE_LANE_TOKENS)
# PROVISIONAL (2026-11-17): the most one small hop of a tool on the IO lane (a cache read or
# write, a DNS lookup, a key or state file) may wait, its wait for a free slot included; see run_io.
# Derivation (the replays, like fetcher._STEP_BUDGET_S): an IO-lane hop waited at most
# 3.8 s for a slot during the bursts, and a cache read ran at most 0.6 s itself; 3.8 + 10 x 0.6, rounded
# up to 10 s. Calibration: a hop past it is a miss (a read) or detached (a write); fetcher's step lines
# name the steps, these hops fail open silently, so read their counts in a replay before changing it.
IO_HOP_BUDGET_S = 10.0


async def run_io(fn: Callable[..., Any], *args: Any, budget: float = IO_HOP_BUDGET_S) -> tuple:
    """From the LOOP: ``fn(*args)`` on a worker thread of the IO lane, waited at most ``budget`` seconds
    (OmniSeek's one bounded wait, fetcher._arun_bounded). ``(True, result)``, or ``(False, None)`` past the
    budget: the thread is detached and finishes on its own (a write still lands), and the caller takes
    its fail-open path (a cache read past it is a miss). Re-raises ``fn``'s exception. For a hop whose
    work is small and whose wait is mostly for a slot: when every slot is held, an unbounded hop waits
    as long as the holders do (11-17: 89 minutes)."""
    from omniseek.core import fetcher  # fetcher imports this module at its top: import at call time
    return await fetcher._arun_bounded(anyio.to_thread.run_sync(fn, *args, limiter=IO_LANE), budget)


async def run_cpu(fn: Callable[..., Any], *args: Any, cancellable: bool = False) -> Any:
    """From the LOOP: ``fn(*args)`` in a worker process of the process lane; returns its result or
    re-raises its exception. ``fn`` module-level, ``args`` picklable (functools.partial of such a
    function for keywords). Workers are anyio's: started on demand, reused, ended after 5 idle minutes
    and when the loop ends; a worker imports only the modules of the functions it is sent.

    ``cancellable`` (anyio 4.13 to_process semantics): False, the default, shields the wait for the
    answer, so cancelling the caller lets the call finish and the worker goes back to the pool; True
    lets a cancellation through: anyio then kills the worker (SIGKILL) and drops it from the pool, and
    the next call starts a fresh one. A caller that bounds the call with a cancel scope passes True, so
    a worker stuck past the bound is replaced instead of holding a slot of the lane.

    Side effect, once per process: the main module's ``__file__`` becomes None (_skip_main_in_workers)."""
    _skip_main_in_workers()
    # The caller's deadline (the gates' one, _guard.deadline_until: a fan-out source, a URL read, a
    # health probe) holds here too: a call still waiting for a slot when it comes is not started
    # (GateBusy, the gates' own sentence). Without it a burst of broad searches left hundreds of parse
    # calls queued behind the lane's workers (two then) for minutes after their callers had answered, each
    # holding its input (the replay of 11-17's burst: 400 to 550 queued 70 s after the last answer,
    # the footprint held at 4.6 to 5 GB by them). Work outside a deadline (the ranking, a graph build)
    # waits; the ranking bounds itself (rank.amerge_rank's timeout). Where the caller waits longer for an
    # answer than for its gates (a broad sweep's late paper source), the lane's wait follows the answer's
    # (_guard.answer_deadline_until).
    from omniseek.core import _guard  # imported here: _guard's importers sit above this module
    until = _guard.current_answer_deadline()
    admitted = False
    t0 = time.monotonic()
    with anyio.move_on_after(None if until is None else max(0.0, until - t0)):
        await PROC_LANE.acquire()
        admitted = True
    if not admitted:
        raise _guard.GateBusy(_guard.deadline_refusal("process lane", time.monotonic() - t0))
    try:
        pid, out = await anyio.to_process.run_sync(_tagged, fn, *args, cancellable=cancellable,
                                                   limiter=_PROC_SLOTS)
    finally:
        PROC_LANE.release()
    LANE_PIDS.add(pid)
    return out


async def run_bulk(fn: Callable[..., Any], *args: Any) -> Any:
    """``run_cpu`` for the parse of a whole published file that is kept for weeks (a funding agency's year
    of grants), in a worker of the BULK lane. No deadline holds here, however late the caller is: what the
    parse makes goes into the cache for the calls after this one, and a file thrown away would be
    downloaded again by each of them."""
    _skip_main_in_workers()
    pid, out = await anyio.to_process.run_sync(_tagged, fn, *args, limiter=BULK_LANE)
    LANE_PIDS.add(pid)
    return out


def _skip_main_in_workers() -> None:
    """An anyio worker re-runs the parent's main module as ``__mp_main__`` when that module has a file (so
    a pickled function of ``__main__`` resolves, as with multiprocessing). OmniSeek never sends one, and the
    re-run is all cost or harm: the HTTP service's main (serve_http) loads the whole eye and reads the
    bearer token, about 0.5 GB per worker against about 0.07 GB for what the parsers import; a script
    without a ``__name__ == "__main__"`` guard (a test script, say) would run again in every worker, and
    start workers of its own from there. Without a file the worker skips that step."""
    main = sys.modules.get("__main__")
    if main is not None and getattr(main, "__file__", None):
        main.__file__ = None


def _tagged(fn: Callable[..., Any], *args: Any) -> tuple:
    """Runs IN the worker: ``fn(*args)`` and this worker's pid (run_cpu records it, see LANE_PIDS)."""
    return os.getpid(), fn(*args)


def bind() -> None:
    """Capture the RUNNING loop as the bridge's target. MUST be called from the loop (the lifespan
    startup does it); raises anyio.NoEventLoopError anywhere else."""
    global _token
    _token = anyio.lowlevel.current_token()


def run(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """From a THREAD: run ``await fn(*args, **kwargs)`` on the bound loop and BLOCK for its result
    (re-raises its exception). See the module docstring for the guarantees and the failures."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("portal.run called from a thread running an event loop would deadlock it; "
                           "await the coroutine there instead")
    return anyio.from_thread.run(functools.partial(fn, *args, **kwargs), token=_token)


def call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """From SYNC code that may run anywhere (a script, a thread of the service, a test): ``await
    fn(*args, **kwargs)`` and block for its result. The service's loop when this process has one (the
    bound token, or the loop of an AnyIO worker thread), exactly as ``run``; in a process that never
    bound a loop, this process's OWN loop (started once, on a daemon thread, kept for the life of the
    process), so the pooled async clients stay on one loop however many calls come. This is what the
    sources' one sync entry (``sources._base.SourceBase.search``) goes through."""
    try:
        return run(fn, *args, **kwargs)
    except anyio.NoEventLoopError:
        pass
    return anyio.from_thread.run(functools.partial(fn, *args, **kwargs), token=_own_loop())


_own_token: Optional[anyio.lowlevel.EventLoopToken] = None
_own_lock = threading.Lock()


def _own_loop() -> anyio.lowlevel.EventLoopToken:
    """The token of this process's own loop (``call`` in a process with no bound loop), started once."""
    with _own_lock:
        if _own_token is None:
            ready = threading.Event()

            async def _serve() -> None:
                global _own_token
                _own_token = anyio.lowlevel.current_token()
                ready.set()
                await anyio.sleep_forever()

            threading.Thread(target=anyio.run, args=(_serve,), name="eye-own-loop", daemon=True).start()
            ready.wait()
        return _own_token


def run_standalone(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """For a process with NO service loop (a CLI, a script, an offline test): start this process's one
    loop, bind the bridge to it while ``fn(*args, **kwargs)`` runs on a worker thread, then put the
    previous binding back. Returns fn's result."""
    async def _main():
        global _token
        prev = _token
        bind()
        try:
            return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs), limiter=IO_LANE)
        finally:
            _token = prev
    return anyio.run(_main)

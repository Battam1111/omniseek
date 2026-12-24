"""Shared backend load-guard: one concurrency cap + one rate pacer + one circuit breaker.

Extracts the byte-identical guard machinery that ``_openalex``, ``_s2`` and ``_github`` each
carried verbatim (the 2026-07-01 parsimony audit): an in-flight cap (now ``FairPermits``), a
min-interval request-start pacer under its own lock, and a consecutive-failure circuit breaker
over a ``{fails, open_until, last_429, ...}`` state dict guarded by its own lock. Those three
modules differed ONLY in constants (concurrency cap, pace interval) and in how they wired these
primitives at their call sites; the primitives themselves were the same code three times. This is
that code once. It is judgment-free plumbing: it owns the storage (``.state`` dict, ``.lock``,
``.sema``, the pace lock/state) and the primitive operations, and each backend keeps its own
API-specific wrappers, pacing call sites, health probes and error/log wording by reaching the
primitives here (including reading ``.state`` fields the health probes surface, and stamping
``last_429`` exactly as the backends do today).
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import logging
import math
import threading
import time
from typing import Callable, Iterable, Optional

import anyio

from omniseek.core import _probe

logger = logging.getLogger(__name__)

# WHO HOLDS A GATE IS A CREDENTIAL. A gate knows its holder only by the object
# handed to it: re-entry (``held_by``), the lease and the give-back all name that object, never the task
# or thread that happens to run the code. An async caller that hands none is held by its running task,
# the convention of anyio's ``CapacityLimiter`` (``acquire`` borrows on behalf of ``current_task()``),
# so a child task stays a holder of its own: a new request that takes a gate like any other (review,
# pending 2). A sync entry (``upstreams.egress``) makes a ``Holder`` at the start of its blocking call,
# enters the async gate with it through ``portal.call`` and gives the gate back with it through another
# ``portal.call``: two tasks on the loop, one holder.
class Holder:
    """An explicit holder credential: one blocking call that holds gates across several portal calls."""

    __slots__ = ("name",)

    def __init__(self, name: Optional[str] = None) -> None:
        self.name = name or f"thread {threading.current_thread().name}"

    def get_name(self) -> str:
        return self.name


def _holder(holder=None):
    """The holder a gate records: ``holder`` when given, else the running asyncio task."""
    return holder if holder is not None else asyncio.current_task()


def _holder_label(holder) -> str:
    return getattr(holder, "get_name", lambda: None)() or repr(holder)


# REQUESTS THAT WERE SENT (design decision of 2026-09-29). A hold's reservation is handed back
# only when nothing was sent after it was made. Every hold registers a handle in the current context
# while it runs; recording a response (upstreams.observe calls mark_sent) marks every handle
# registered in that context as sent. So a failure after a response (a same-host hop that cannot
# connect, a later hop turned away by another host's gate) no longer hands back a start slot and a
# window place for a request that did reach the upstream.
_active_holds: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_active_holds", default=())


class HoldHandle:
    """What ``ahold`` yields (``aslot`` and ``bounded_async_slot`` register one too): ``sent`` turns
    True once a response arrived while it was held.
    It also carries the permit's lease, so the request's progress can renew it (``renew``), and the
    gate that gave it (``guard``), whose spacing the request's departure keeps (``adepart``)."""

    __slots__ = ("sent", "active", "pool", "lease", "request_s", "guard", "departed")

    def __init__(self, pool=None, lease=None, request_s: Optional[float] = 0.0, guard=None) -> None:
        self.sent = False
        self.active = True
        self.pool, self.lease, self.request_s = pool, lease, request_s
        self.guard, self.departed = guard, False

    def renew(self) -> None:
        """Data arrived for this request: its lease now ends ``request_s`` from now (never earlier
        than it already did). A holder that makes no progress is not renewed and is reclaimed. A
        request whose own timeout is unknown (``request_s`` None) has no lease to renew."""
        if (self.active and self.pool is not None and self.lease is not None
                and self.request_s is not None):
            self.pool.renew(self.lease, time.monotonic() + self.request_s)


def mark_sent() -> None:
    """A response arrived: every hold running in this context has had its request sent."""
    for handle in _active_holds.get():
        handle.sent = True


# RENEWED BY PROGRESS (design decision of 2026-09-29 on section 17.5, item 2). Where OmniSeek sees a
# request's body arrive (http's progress streams, the curl tier's download loop), every block of data
# renews the leases of the holds that request runs under; they are taken once, when the response
# arrives (``active_handles``), so the renewal reaches them wherever the body is read.
def active_handles() -> tuple:
    """The holds running in this context now."""
    return tuple(h for h in _active_holds.get() if h.active)


def renew_handles(handles: tuple) -> None:
    """A block of the body arrived: renew these holds' leases (see ``HoldHandle.renew``)."""
    for handle in handles:
        handle.renew()


# SPACED AT THE DEPARTURE. The start slot is when a hold's body begins; the request
# leaves later, after work that differs from one request to the next (the first builds its client:
# about 10 ms), so two departures measured on the wire came 2.99 s apart behind arXiv's 3 s slots. The
# moment a request is handed to the transport (OmniSeek's httpx request hook, the curl tier's send)
# calls ``adepart``: each gate it runs under that declares ``min_interval_s`` waits until that long
# (plus the clock's resolution, see ``_clock_slack``) after its previous departure. Once per hold: a
# same-host redirect hop continues the same visit (upstreams.AsyncHopGates) and does not wait again.
def _departing(handles: tuple) -> tuple[list, float]:
    """Reserve this request's departure on every gate it runs under: (those gates, seconds to wait)."""
    gs = [h.guard for h in handles if h.guard is not None and not h.departed]
    for h in handles:
        h.departed = True
    if not gs:
        return gs, 0.0
    at = max(g.reserve_departure() for g in gs)
    for g in gs:
        g.note_departure(at)
    return gs, max(0.0, at - time.monotonic())


def _departed(gates: list) -> None:
    """The wait is over: the request leaves now, which is later than reserved when the sleep woke late;
    the next departure counts from this moment."""
    now = time.monotonic()
    for g in gates:
        g.note_departure(now)


async def adepart(handles: tuple) -> None:
    """A request under these holds is handed to the transport now: wait for its departure (see above)."""
    gates, wait = _departing(handles)
    if wait > 0:
        await anyio.sleep(wait)
        _departed(gates)


def _register_hold(handle: HoldHandle):
    live = tuple(h for h in _active_holds.get() if h.active)
    return _active_holds.set(live + (handle,))


def _unregister_hold(handle: HoldHandle, token) -> None:
    handle.active = False
    try:
        _active_holds.reset(token)
    except (ValueError, RuntimeError):  # left from another context: it is inactive, pruned later
        pass


@contextlib.contextmanager
def holding(handles: Iterable):
    """Run a blocking body in its thread's context with these holds registered: they were taken on the
    loop through ``portal.call``, in a copy of the context that ended with that call, so a response the
    body records (``mark_sent``) or a block of data it reads (``active_handles``) still reaches them."""
    live = tuple(h for h in _active_holds.get() if h.active)
    token = _active_holds.set(live + tuple(h for h in handles if h is not None))
    try:
        yield
    finally:
        try:
            _active_holds.reset(token)
        except (ValueError, RuntimeError):
            pass


# ONE LINE AND LEASES FOR EVERY GATE (design decision of 2026-09-29 on two review findings).
class _Lease:
    """One permit handed out by a ``FairPermits``: who holds it (a holder credential, see ``Holder``) and
    when its lease ends (None: not set yet). ``active`` turns False when it is given back or reclaimed."""

    __slots__ = ("holder", "expires_at", "active", "since")

    def __init__(self, holder, expires_at: Optional[float]) -> None:
        self.holder, self.expires_at, self.active, self.since = holder, expires_at, True, time.monotonic()


class _Waiter:
    """One place in a ``FairPermits`` line: a coroutine waiting on ``fut`` of its ``loop``."""

    __slots__ = ("holder", "expires_at", "loop", "fut", "lease")

    def __init__(self, holder, expires_at: Optional[float], loop, fut) -> None:
        self.holder, self.expires_at = holder, expires_at
        self.loop, self.fut = loop, fut
        self.lease: Optional[_Lease] = None   # set, under the pool's lock, when a permit is handed over


def _resolve(fut) -> None:
    if not fut.done():
        fut.set_result(True)


class FairPermits:
    """The permits of one gate: a counting semaphore with three things a threading semaphore lacks.

    FIRST COME, FIRST SERVED. Every caller waits in ONE line, and a permit that comes free
    goes straight to the first of them, woken by ``call_soon_threadsafe`` on its own loop (a process
    may run more than one loop: the service's and portal's own). A newcomer never takes a permit while
    anyone is in line, so a caller that sends one request after another can no longer keep a
    single-permit gate to itself. A coroutine cancelled after a permit was handed to it passes the
    permit on.

    LEASES. The gate does not trust a holder to give a permit back. A permit taken with
    ``atake`` carries a lease ending at ``expires_at``; a ``BackendGuard`` hold sets it (``renew``) to
    the caller's deadline plus the request's own timeout; when it runs out, the pool takes the permit
    back, logs it and counts it (``reclaimed``), and the late holder's ``give_back`` is then a no-op,
    so a permit is never returned twice. Leases are checked whenever a permit is asked for and while
    anyone waits (a waiter wakes at the earliest expiry), so a stuck holder blocks a line no longer
    than its lease.

    WHO HOLDS IT. Every permit names its holder, the credential handed to
    ``atake`` (see ``Holder``), and ``held_by(holder)`` reads the live leases, so a record never
    outlives its permit, whichever task gives the permit back. ``_value`` is the number of free permits
    and ``_initial_value`` the cap, as on a threading semaphore. (The sync ``take`` and the
    threading-semaphore ``acquire``/``release`` were deleted: a blocking caller holds a
    gate through ``upstreams.egress``, which enters the async one with a credential of its own.)"""

    def __init__(self, n: int, name: str = "gate") -> None:
        self._initial_value = n
        self._name = name
        self._free = n
        self._lock = threading.Lock()
        self._waiters: collections.deque = collections.deque()
        self._leases: list = []   # live leased permits
        self.reclaimed = 0
        self.peak = 0             # the most permits ever held at once since the process started

    @property
    def _value(self) -> int:
        return self._free

    # ── under self._lock ──────────────────────────────────────────────────────────────────────────
    def _lease_locked(self, holder, expires_at: Optional[float]) -> _Lease:
        lease = _Lease(holder, expires_at)
        self._leases.append(lease)
        self.peak = max(self.peak, len(self._leases))
        return lease

    def _hand_over_locked(self) -> None:
        """A permit came free: it goes to the first waiter still in line, else back to the pool."""
        while self._waiters:
            w = self._waiters.popleft()
            lease = self._lease_locked(w.holder, w.expires_at)
            try:
                w.loop.call_soon_threadsafe(_resolve, w.fut)
            except RuntimeError:  # its loop is closed: nobody is there to take it
                self._drop_locked(lease)
                continue
            w.lease = lease
            return
        self._free += 1

    def _drop_locked(self, lease: _Lease) -> None:
        lease.active = False
        if lease in self._leases:
            self._leases.remove(lease)

    def _give_back_locked(self, lease: _Lease) -> None:
        if lease.active:
            self._drop_locked(lease)
            self._hand_over_locked()

    def _reclaim_locked(self, now: float) -> None:
        for lease in [x for x in self._leases if x.expires_at is not None and x.expires_at <= now]:
            self.reclaimed += 1
            logger.warning("%s: a permit held %.1fs by %s outlived its lease; the gate took it back",
                           self._name, now - lease.since, _holder_label(lease.holder))
            self._give_back_locked(lease)

    def _next_expiry_locked(self) -> Optional[float]:
        ends = [x.expires_at for x in self._leases if x.expires_at is not None]
        return min(ends) if ends else None

    def _take_now_locked(self, holder, expires_at: Optional[float]) -> Optional[_Lease]:
        self._reclaim_locked(time.monotonic())
        if self._free > 0 and not self._waiters:
            self._free -= 1
            return self._lease_locked(holder, expires_at)
        return None

    def _wait_step_locked(self, w: _Waiter, until: Optional[float]) -> "tuple[bool, float]":
        """(done, seconds to wait before the next look). Done: ``w.lease`` holds the permit, or the
        wait is over without one (``w`` has left the line)."""
        if w.lease is not None:
            return True, 0.0
        now = time.monotonic()
        self._reclaim_locked(now)   # may hand a reclaimed permit to w
        if w.lease is not None:
            return True, 0.0
        if until is not None and now >= until:
            self._waiters.remove(w)
            return True, 0.0
        # math.inf (a caller with no deadline waits in line without bound) is no moment to wake at
        ends = [t for t in (until, self._next_expiry_locked()) if t is not None and t != math.inf]
        return False, (min(ends) - now) if ends else -1.0

    # ── leased permits ────────────────────────────────────────────────────────────────────────
    async def atake(self, holder, until: Optional[float],
                    expires_at: Optional[float]) -> Optional[_Lease]:
        """A permit held by ``holder`` whose lease ends at ``expires_at``, waiting in line until ``until``
        (None: take it only if one is free now and nobody is in line; ``math.inf``: wait as long as it
        takes). None when none came in time. Waits on a future of the running loop (no thread and no
        polling); cancelled, it leaves the line and passes on a permit already handed to it."""
        loop = asyncio.get_running_loop()
        with self._lock:
            lease = self._take_now_locked(holder, expires_at)
            if lease is not None or until is None or until <= time.monotonic():
                return lease
            w = _Waiter(holder, expires_at, loop, loop.create_future())
            self._waiters.append(w)
        try:
            while True:
                with self._lock:
                    done, pause = self._wait_step_locked(w, until)
                    if done:
                        return w.lease
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(w.fut), None if pause < 0 else max(pause, 0.0))
        except BaseException:
            self._leave_line(w)
            raise

    def _leave_line(self, w: _Waiter) -> None:
        """A waiter stops waiting (cancelled, interrupted): out of the line, and a permit already
        handed to it goes on to the next in line."""
        with self._lock:
            if w.lease is not None:
                self._give_back_locked(w.lease)
            elif w in self._waiters:
                self._waiters.remove(w)

    def renew(self, lease: Optional[_Lease], expires_at: float) -> None:
        """Move a live lease's end to ``expires_at`` when that is later (the request is making
        progress); a lease taken without an end (``expires_at`` None) gets this one, which is how a
        ``BackendGuard`` hold starts it once its request's start is reserved. A no-op for a lease
        already given back or reclaimed."""
        if lease is None:
            return
        with self._lock:
            if lease.active and (lease.expires_at is None or expires_at > lease.expires_at):
                lease.expires_at = expires_at

    def give_back(self, lease: Optional[_Lease]) -> None:
        """Return a permit. A no-op when the pool has already taken it back (its lease ran out)."""
        if lease is None:
            return
        with self._lock:
            self._give_back_locked(lease)

    def held_by(self, holder) -> bool:
        """Whether ``holder`` holds a live leased permit of this gate now."""
        with self._lock:
            self._reclaim_locked(time.monotonic())
            return any(x.holder is holder for x in self._leases)

    def reclaim_expired(self) -> None:
        """Take back the permits whose lease has run out (the health view calls this before it reads)."""
        with self._lock:
            self._reclaim_locked(time.monotonic())


# THE CALLER'S DEADLINE (design decision 2). The caller's own
# deadline is the ONE bound on how long a declared gate keeps it waiting: a full gate is a line, the
# permit wait and the start wait together run until the caller's deadline, across every gate one
# request passes, and only then is the request turned away unsent. A shorter per-gate ceiling
# (12 s for arXiv: four requests at one every 3 s) turned away half of an ordinary 8-question
# fan-out that would have gone out had it queued. The deadline rides this
# context variable from where it is decided (search, omniseek_read, the health probe, field_skeleton, the
# curator's bounded steps) down to the gates; code with no deadline set waits in line until served.
# Monotonic seconds (time.monotonic), absolute.
_deadline_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_deadline", default=None)


@contextlib.contextmanager
def deadline_until(at: Optional[float]):
    """Inside this block no gate waits past monotonic time ``at``; an earlier deadline already in
    force wins. ``None`` changes nothing."""
    if at is None:
        yield
        return
    cur = _deadline_var.get()
    token = _deadline_var.set(at if cur is None else min(cur, at))
    try:
        yield
    finally:
        _reset_deadline(token)


def _reset_deadline(token) -> None:
    try:
        _deadline_var.reset(token)
    except (ValueError, RuntimeError):  # reset from another context: the value dies with it
        pass


def deadline_after(seconds: Optional[float]):
    """``deadline_until`` ``seconds`` from now (``None`` changes nothing)."""
    return deadline_until(None if seconds is None else time.monotonic() + max(0.0, float(seconds)))


def current_deadline() -> Optional[float]:
    """The caller's deadline in force here (monotonic seconds), or None."""
    return _deadline_var.get()


# THE ANSWER'S DEADLINE, where the caller waits for a source's answer longer than it lets that source's
# requests queue in its gates: a broad sweep waits for its late paper sources to _PAPER_DEADLINE_S (45 s) but
# keeps their gates at its own 11 s. What comes after the answer is part of the answer and waits to this one:
# the parse's slot in the process lane (portal.run_cpu), and the wait for another caller's fetch of the same
# cache key (cache._await_flight). Held to the gates' deadline, an answer that came at 17.7 s was refused its
# parse ("process lane: no start before the caller's deadline"), dropped and never cached (biorxiv,
# 2026-12-08). With none set it is the gates' deadline. Set it OUTSIDE deadline_until: it takes an earlier
# outer deadline (the answer's, else the gates') as it finds it.
_answer_deadline_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_answer_deadline", default=None)


@contextlib.contextmanager
def answer_deadline_until(at: Optional[float]):
    """Inside this block the waits after a source's answer (the process lane, a cache flight) last until
    monotonic time ``at``, not the gates' deadline; an earlier deadline already in force wins. ``None``
    changes nothing."""
    if at is None:
        yield
        return
    cur = current_answer_deadline()
    token = _answer_deadline_var.set(at if cur is None else min(cur, at))
    try:
        yield
    finally:
        try:
            _answer_deadline_var.reset(token)
        except (ValueError, RuntimeError):  # reset from another context: the value dies with it
            pass


def current_answer_deadline() -> Optional[float]:
    """How long the caller waits for the answer here: answer_deadline_until's, else the gates' deadline."""
    answer = _answer_deadline_var.get()
    return _deadline_var.get() if answer is None else answer


# WHO ASKED. A gate refusal says which part of OmniSeek sent the request (search, ingest for the recall
# index, health check, sensor, prewarm), so the refusals can be counted per initiator instead of guessed
# from time windows. Set where the work starts; like the deadline it rides a context variable (a pool
# thread is handed it explicitly).
_initiator_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_initiator", default=None)


@contextlib.contextmanager
def initiator(label: Optional[str], *, keep_outer: bool = False):
    """Inside this block requests are attributed to ``label``. ``keep_outer``: an initiator already in
    force wins (a sensor's search stays the sensor's). ``None`` changes nothing."""
    if label is None or (keep_outer and _initiator_var.get() is not None):
        yield
        return
    token = _initiator_var.set(label)
    try:
        yield
    finally:
        try:
            _initiator_var.reset(token)
        except (ValueError, RuntimeError):  # reset from another context: the value dies with it
            pass


def current_initiator() -> Optional[str]:
    """The initiator in force here, or None."""
    return _initiator_var.get()


# NAMED OR SWEPT. True inside a broad sweep's per-source task: the caller did not name this source. A
# source whose extra step spends a paid monthly quota takes that step only for a caller who named it.
_swept_var: contextvars.ContextVar = contextvars.ContextVar("omniseek_eye_swept", default=False)


@contextlib.contextmanager
def swept(on: bool):
    """Inside this block the source was reached by a broad sweep (``on``), not named by the caller."""
    token = _swept_var.set(bool(on))
    try:
        yield
    finally:
        try:
            _swept_var.reset(token)
        except (ValueError, RuntimeError):  # reset from another context: the value dies with it
            pass


def in_broad_sweep() -> bool:
    """Whether this source runs because of a broad sweep, not because the caller named it."""
    return _swept_var.get()


def wait_until(max_wait: float) -> float:
    """``max_wait`` seconds from now, or the caller's deadline when that comes first: the wait of a
    module's own in-process semaphore (``bounded_async_slot``), which a declared gate does not use."""
    until = time.monotonic() + max(0.0, float(max_wait))
    d = _deadline_var.get()
    return until if d is None else min(until, d)


def deadline_refusal(name: str, waited: float, tail: str = "") -> str:
    """THE sentence for a request a declared gate turned away unsent: the caller's deadline came (or
    its next allowed start fell past it) before the request could start. Names the gate, how long this
    request waited at it, and (``tail``) the URL; who asked is added when ``tail`` does not carry it.
    ``_probe.held_reason`` reads it by ``_probe.DEADLINE_WORDS``."""
    if "by=" not in tail:
        tail = f"{tail} [by={_initiator_var.get() or '?'}]"
    return (f"{name}: {_probe.DEADLINE_WORDS} (waited {max(0.0, waited):.1f}s at the gate); "
            f"not sent{tail}")


class GateBusy(TimeoutError):
    """A shared concurrency gate did not free a permit within its caller budget."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        _probe.note_held(str(self))   # a running health check records that nothing was sent


class RequestNotSent(Exception):
    """Thrown into a hold to say its request never left (see upstreams.AsyncHopGates.close(unsent=True))."""


# REQUESTS THAT NEVER LEFT. A hold reserves its start slot, and a place in every window,
# before its body runs. When the body ends in one of these exceptions the request was not sent (a later
# gate refused it, the connection was never made, it was cancelled while still waiting), so the
# reservation is handed back instead of starving the requests that do go out. Other layers register
# their own "not sent" exceptions (upstreams: UpstreamBusy; http: httpx.ConnectError / ConnectTimeout).
_UNSENT: tuple = (GateBusy, RequestNotSent)


def register_unsent(*types) -> None:
    """Add exception types that mean "the request inside the hold was never sent"."""
    global _UNSENT
    _UNSENT = tuple(dict.fromkeys(_UNSENT + tuple(types)))


# ASYNC ADMISSION WITHOUT A WORKER THREAD (2026-09-29). Waiting for a permit in
# anyio.to_thread.run_sync(sema.acquire, True, max_wait) under a shield is unsafe: asyncio's own
# task.cancel() (asyncio.run cancelling a detached straggler when an omniseek_gather child returns) is not
# stopped by AnyIO's shield, so the coroutine ends, the worker thread goes on to take the permit, and
# nothing gives it back (a one-permit gate stays full until a restart); the wait also holds one of the
# loop's worker-thread tokens. A gate's permits (FairPermits) are waited for in its one line on a future (atake); a plain semaphore
# handed to bounded_async_slot is polled with a non-blocking acquire, the way fetcher._aegress admits
# egress. Either way the permit is taken inside the coroutine or not at all, so no cancellation can
# strand it, and no thread waits.
_ADMISSION_POLL_S = 0.02


async def _apoll_acquire(gate, until: float) -> bool:
    """Take a permit of the threading semaphore ``gate`` by polling, until monotonic time ``until``."""
    if gate.acquire(blocking=False):
        return True
    while True:
        left = until - time.monotonic()
        if left <= 0:
            return False
        await anyio.sleep(min(_ADMISSION_POLL_S, left))
        if gate.acquire(blocking=False):
            return True


def _request_s(request_s: Optional[float], max_wait: float) -> float:
    """The request's own timeout; a path that cannot say it gets its semaphore's ``max_wait`` instead."""
    return float(request_s) if request_s is not None else float(max_wait)


def _lease_end(end: float, request_s: Optional[float], max_wait: float) -> float:
    """When a permit taken now must be back: the end of the caller's waiting budget plus the request's
    own timeout (renewed by the request's progress, see ``HoldHandle.renew``)."""
    return end + _request_s(request_s, max_wait)


@contextlib.asynccontextmanager
async def bounded_async_slot(
    gate,
    max_wait: float,
    on_busy: Callable[[float], BaseException],
    *,
    request_s: Optional[float] = None,
):
    """Acquire a gate with a finite wait (``max_wait``, cut to the caller's deadline) and guaranteed
    release, cancellation-safe: the permit is taken inside this coroutine (a ``FairPermits`` gate in
    its line with a lease, any other gate by polling, ``_apoll_acquire``), so no cancellation can leave
    it taken, and no worker thread waits. A saturated gate fails fast at ``max_wait`` (or the caller's
    deadline); a deadline already past refuses at once."""
    end = wait_until(max_wait)
    left = end - time.monotonic()
    if left <= 0:
        # Nothing tried: the caller's time is already up (not a saturated gate)
        logger.info("gate not tried: past the caller's budget (free=%s) [by=%s]",
                    getattr(gate, "_value", "?"), _initiator_var.get() or "?")
        raise on_busy(0.0)
    if isinstance(gate, FairPermits):
        lease = await gate.atake(_holder(), end, _lease_end(end, request_s, max_wait))
        acquired = lease is not None
    else:
        lease, acquired = None, await _apoll_acquire(gate, end)
    if not acquired:
        # Record WHY the wait failed. A saturated gate reads the same to the caller whether the
        # permits are in flight (real load, self-shedding working) or stuck (nothing running, yet
        # nothing free), and the second case is a bug that only shows up as sources going dark:
        # six Stack Exchange sources sat unusable behind a gate whose permits never came back,
        # and there was nothing in the logs to tell the two apart. _value is the
        # gate's free-permit counter, read defensively because a plain semaphore's is not API.
        logger.warning("gate saturated: no permit after %.1fs (free=%s) [by=%s]",
                       left, getattr(gate, "_value", "?"), _initiator_var.get() or "?")
        raise on_busy(max_wait)
    handle = HoldHandle(gate, lease, _request_s(request_s, max_wait)) if lease is not None else None
    token = _register_hold(handle) if handle is not None else None
    try:
        yield
    finally:
        if handle is not None:
            _unregister_hold(handle, token)
            gate.give_back(lease)
        else:
            gate.release()


def _clock_slack() -> float:
    """How far a reading of the gate's clock (``time.monotonic``) can trail the true moment: the clock's
    resolution. A reading only says the true moment is in [reading, reading + resolution), so a request
    started at a slot measured on that clock can leave up to one resolution after it, and the next slot
    must clear that by the full interval. 1e-9 on Linux and macOS; 0.015625 s on Windows before
    Python 3.13, where ``time.monotonic`` is GetTickCount64 (one tick every 15.6 ms)."""
    return float(time.get_clock_info("monotonic").resolution)


class Reservation:
    """One reserved request start: when it is (``start``, monotonic), how long the caller waits for it,
    and the pacer state before and after, so an unsent request can hand it back (``BackendGuard.refund``)."""

    __slots__ = ("start", "wait", "prev_next_at", "next_at")

    def __init__(self, start: float, wait: float, prev_next_at: float, next_at: float) -> None:
        self.start, self.wait, self.prev_next_at, self.next_at = start, wait, prev_next_at, next_at


# WHAT THE BREAKER COUNTS. The breaker is there to stop sending to an
# upstream that is down or calling a halt; it counts only failures that say so: no connection, a
# timeout, a 5xx, a 429, the upstream's own rate-limit answer (``throttled``: GitHub's secondary-rate
# 403, OpenAlex's budget 429), and any failure whose cause is not known. An answer that names the
# thing asked for as absent (404, 410), or the request itself as wrong (400, 422), shows an upstream
# that is up and answering: it is not counted, and neither is an adapter's settled "not there"
# (``settled``, the answer it marks ``diag.note(..., final=True)``). Before this, reading five GitHub
# issues that do not exist opened the GitHub breaker and blocked every GitHub read for two minutes.
# Every BackendGuard user goes through ``record_fail``, which applies this one rule.
NOT_UPSTREAM_FAULT_STATUS = frozenset({400, 404, 410, 422})


def failure_status(exc: Optional[BaseException]) -> Optional[int]:
    """The HTTP status a failure carries, or None: ``exc.response.status_code`` (httpx's
    HTTPStatusError and its kin), else an int ``status_code`` / ``status`` on the exception."""
    if exc is None:
        return None
    for holder in (getattr(exc, "response", None), exc):
        for attr in ("status_code", "status"):
            st = getattr(holder, attr, None) if holder is not None else None
            if isinstance(st, int) and not isinstance(st, bool):
                return st
    return None


def counts_against_upstream(exc: Optional[BaseException] = None, *, status: Optional[int] = None,
                            throttled: bool = False, settled: bool = False) -> bool:
    """True when this failure says the upstream is unhealthy, so the breaker counts it (the rule
    above). ``status`` wins over the one read off ``exc``; ``throttled`` always counts."""
    if throttled:
        return True
    if settled:
        return False
    st = status if status is not None else failure_status(exc)
    return st not in NOT_UPSTREAM_FAULT_STATUS


# RETRIES AND OTHER CHANNELS FOLLOW THE SAME RULE. A failure the breaker
# does not count is an answer: sending the same request again, or the same request down another
# channel (OpenAlex's second lane, Jina after a plain fetch), gets the same answer and spends the
# upstream's budget for nothing. Before this, reading one GitHub issue that does not exist sent two
# requests and an OpenAlex 404 went out up to four times. Every retry and channel switch of OmniSeek
# asks ``counts_against_upstream`` (an exception) or ``answered`` (the failure records an egress
# helper noted through diag, for a helper that returns None instead of raising).
def answered(records: Optional[Iterable]) -> bool:
    """True when one of these failure records (``diag.note`` / ``diag.tap`` records) is an answer
    the breaker does not count: a status in ``NOT_UPSTREAM_FAULT_STATUS`` or an adapter's settled
    ``final`` record. Such a request is not sent again and not sent down another channel."""
    for rec in records or ():
        if not isinstance(rec, dict) or (rec.get("status") is None and not rec.get("final")):
            continue  # no answer in it (no connection, a timeout, a gate that sent nothing)
        if not counts_against_upstream(status=rec.get("status"), settled=bool(rec.get("final"))):
            return True
    return False


def refuse_cache_only(url: Optional[str] = None) -> None:
    """In cache-only mode no gate lets a request through (``cache.not_kept``): the last place every request
    passes, for a way out that does not look at the flag itself."""
    from omniseek.core import cache   # here, not above: cache imports this module
    if cache.cache_only():
        raise cache.not_kept(url)


class BackendGuard:
    """One backend's concurrency cap + rate pacer + circuit breaker.

    ``name`` names the backend for the breaker-open log line. ``max_inflight`` sizes the
    ``FairPermits`` (one first-come-first-served line, leased permits). ``break_after`` /
    ``break_for_s`` are the consecutive-failure count that
    opens the circuit and the seconds it stays open. ``min_interval_s`` is the minimum spacing
    between request STARTS enforced by the start slot of ``ahold`` (0.0 = no pacing, for a
    semaphore-only user).
    ``extra_state`` is merged into ``.state`` for backends that carry extra breaker-adjacent fields
    (OpenAlex's per-bucket ``dry_until``). ``log`` overrides the logger the breaker-open warning is
    emitted through, so a backend can keep its own module logger name.

    ``windows`` is an optional list of ``(limit, seconds)`` budgets: at most ``limit`` request STARTS
    in any ``seconds``-long window (an upstream's "25 per minute" / "600 per 5 minutes" / "10,000 per
    hour"). Enforced by the same slot reservation as ``min_interval_s``, so it holds across every
    caller, thread and event loop, and it costs nothing until a window is actually full (unlike a
    min-interval translation of the same budget, which would slow every burst).
    """

    def __init__(self, name: str, max_inflight: int, break_after: int = 5,
                 break_for_s: float = 120.0, min_interval_s: float = 0.0,
                 extra_state: Optional[dict] = None,
                 log: Optional[logging.Logger] = None,
                 windows: Optional[Iterable[tuple]] = None) -> None:
        self.name = name
        self.max_inflight = max_inflight
        self.break_after = break_after
        self.break_for_s = break_for_s
        self.min_interval_s = min_interval_s
        self._log = log or logger
        # (limit, seconds) budgets and, per budget, the start times of the last ``limit`` reserved
        # requests (a deque capped at ``limit``: an older start can never constrain a future one).
        self.windows: list[tuple[int, float]] = [(int(n), float(s)) for n, s in (windows or ())]
        # Pruned by age (_window_start), not by count, so a reservation that is handed back
        # (refund) can be removed without resurrecting an entry a count limit had dropped.
        self._win_logs = [collections.deque() for _ in self.windows]

        # Concurrency cap: at most ``max_inflight`` in-flight calls across all callers + threads, one
        # first-come-first-served line for every caller, every permit on a lease.
        self.sema = FairPermits(max_inflight, name)

        # Breaker state + its lock. The dict the health probes read directly (fails / open_until /
        # last_429) plus any backend-specific extras merged in.
        self.state: dict = {"fails": 0, "open_until": 0.0, "last_429": 0.0}
        if extra_state:
            self.state.update(extra_state)
        self.lock = threading.Lock()

        # Rate pacer: reserve the next request-start slot under this lock, then sleep (outside it).
        # ``floor``: the latest start a Retry-After (defer) asked for; a refund never rolls the next
        # start back below it.
        # ``sent_at``: when the latest request under this gate was handed to the transport (``adepart``).
        self.pace_state: dict = {"next_at": 0.0, "floor": 0.0, "sent_at": None}
        self.pace_lock = threading.Lock()

    # ── rate pacer ────────────────────────────────────────────────────────────
    def reserve_pace_slot(
            self, on_backlog: Optional[Callable[[float], Optional[BaseException]]] = None, *,
            until: Optional[float] = None) -> float:
        """Reserve the next request-start slot (>= ``min_interval_s`` after the previous) UNDER the pace
        lock and return the seconds to WAIT for it. The caller does the wait itself, ``await anyio.sleep``
        (``ahold``; the OpenAlex egress, ``_openalex``) -- so the async
        egress can honor the SAME shared rate gate WITHOUT holding a thread during the wait. The
        reservation (pure sync arithmetic under a brief lock, no IO) is safe on the event loop.

        ``until`` (monotonic, optional): a start later than this is not reserved; ``on_backlog(wait)``
        (the exception to raise, or None for a GateBusy) is raised instead (shed load + fail fast).
        """
        return self.reserve(on_backlog, until=until).wait

    def reserve(self, on_backlog: Optional[Callable[[float], Optional[BaseException]]] = None, *,
                until: Optional[float] = None) -> "Reservation":
        """Reserve the next request start (>= ``min_interval_s`` after the previous, room in every
        window) UNDER the pace lock and return it; the caller waits ``.wait`` itself. When the start
        would come after ``until`` (the caller's budget, monotonic), nothing is reserved (the backlog
        drains instead of growing) and ``on_backlog(wait)`` (or a GateBusy) is raised.

        The next start is ``min_interval_s`` plus the clock's resolution after this one
        (``_clock_slack``): this request really leaves somewhere in [start, start + resolution), so
        without it a coarse clock (Windows before Python 3.13) lets two starts land up to 15.6 ms
        closer than the interval. Window budgets keep the same margin."""
        with self.pace_lock:
            now = time.monotonic()
            slack = _clock_slack()
            start = self._window_start(max(now, self.pace_state["next_at"]), now, slack)
            wait = start - now
            if until is not None and start > until:
                raise ((on_backlog(wait) if on_backlog is not None else None)
                       or GateBusy(deadline_refusal(self.name, 0.0)))
            gap = self.min_interval_s + slack if self.min_interval_s > 0 else 0.0
            res = Reservation(start, wait, self.pace_state["next_at"], start + gap)
            self.pace_state["next_at"] = res.next_at
            for log in self._win_logs:
                log.append(start)
        return res

    def reserve_departure(self) -> float:
        """When a request now handed to the transport may leave (monotonic): ``min_interval_s`` plus
        the clock's resolution after the previous departure, or now; reserved under the pace lock, so
        two requests reaching the transport together are spaced too (see ``adepart``)."""
        with self.pace_lock:
            now = time.monotonic()
            last = self.pace_state.get("sent_at")
            at = now
            if last is not None and self.min_interval_s > 0:
                at = max(now, last + self.min_interval_s + _clock_slack())
            self.pace_state["sent_at"] = at
        return at

    def note_departure(self, at: float) -> None:
        """The request leaves at ``at`` (another gate it runs under may hold it back past its own slot)."""
        with self.pace_lock:
            last = self.pace_state.get("sent_at")
            self.pace_state["sent_at"] = at if last is None else max(last, at)

    def refund(self, res: "Reservation") -> None:
        """Hand back a reservation whose request never left: its place in every window,
        and the start slot itself when nothing has been reserved after it, never earlier than the
        latest Retry-After asked for."""
        with self.pace_lock:
            for log in self._win_logs:
                try:
                    log.remove(res.start)
                except ValueError:
                    pass
            if self.pace_state["next_at"] == res.next_at:
                self.pace_state["next_at"] = max(res.prev_next_at, self.pace_state.get("floor", 0.0))

    def _window_start(self, start: float, now: float, slack: float = 0.0) -> float:
        """The earliest start >= ``start`` that leaves room in every (limit, seconds) window. Called
        under the pace lock. ``slack`` is the clock's resolution (see ``reserve``): a logged start
        really left up to that much after it, so a new start clears it by ``seconds + slack``.
        Entries at or before ``now - seconds - slack`` can never constrain a start at or after
        ``now`` and are dropped. Reserved starts never decrease (each is >= the previous
        next_at, and a refund rolls next_at back only when nothing was reserved after it), so each
        log is sorted and the entry ``limit`` places from its end is the one a new start must clear.
        Pushing ``start`` for one window can only help the others, so a few passes always settle."""
        for (_limit, secs), log in zip(self.windows, self._win_logs):
            while log and log[0] <= now - secs - slack:
                log.popleft()
        for _ in range(len(self._win_logs) + 1):
            moved = False
            for (limit, secs), log in zip(self.windows, self._win_logs):
                if len(log) >= limit and start < log[-limit] + secs + slack:
                    start = log[-limit] + secs + slack
                    moved = True
            if not moved:
                break
        return start

    def defer(self, seconds: float) -> None:
        """Push the next allowed request start at least ``seconds`` into the future, for EVERY caller
        (an upstream's Retry-After or Stack Exchange's ``backoff``). A caller that would then wait
        past its own budget sheds through its ``on_backlog`` instead of hanging. Counted from the latest
        moment the clock reading allows (reading + resolution, see ``_clock_slack``)."""
        if not seconds or seconds <= 0:
            return
        with self.pace_lock:
            at = time.monotonic() + _clock_slack() + float(seconds)
            self.pace_state["next_at"] = max(self.pace_state["next_at"], at)
            self.pace_state["floor"] = max(self.pace_state.get("floor", 0.0), at)

    # ── who holds it + permit-first hold (the one entry point for a declared upstream) ─────────────
    def held(self, holder=None) -> bool:
        """True iff ``holder`` (default: the running task, see ``Holder``) holds a live permit of this
        guard. The record lives in the gate: it ends with the permit, whichever task gives
        the permit back (or when the lease runs out). A child task is not the holder."""
        try:
            return self.sema.held_by(_holder(holder))
        except Exception:  # noqa: BLE001 (a read of the record must never break an egress)
            return False

    @staticmethod
    def _end(until: Optional[float], wait: bool) -> float:
        """When this hold stops waiting: ``until`` if given, else the caller's deadline, else never
        (``math.inf``: a caller with no deadline waits in line until served); now for a try-once."""
        if not wait:
            return time.monotonic()
        if until is None:
            until = _deadline_var.get()
        return math.inf if until is None else until

    def _start_lease(self, lease, end: float, start: float, request_s: Optional[float]) -> None:
        """The permit's lease ends the request's own timeout after the end of the caller's waiting
        bound (its deadline; with none, the reserved start), renewed by the request's progress (see
        ``HoldHandle.renew``); a request whose timeout is unknown keeps the permit until it gives it
        back."""
        if request_s is not None:
            self.sema.renew(lease, (start if end == math.inf else end) + float(request_s))

    @contextlib.asynccontextmanager
    async def ahold(self, on_refuse: Callable[[float], BaseException], *,
                    until: Optional[float] = None, request_s: Optional[float] = None,
                    wait: bool = True, holder=None):
        """Take a concurrency permit FIRST, then reserve and wait for the request-start slot WHILE
        holding it, then run the body; release on exit.

        The order is the point. Pacing before the permit (a start slot, then a permit) lets callers
        whose slots were reserved while every permit was busy start back to back the moment a slow
        request frees one, so starts can land closer than ``min_interval_s``. Holding the permit
        while waiting for the slot means every start is at least ``min_interval_s`` after the
        previous one, and with ``max_inflight=1`` the upstream sees exactly one request at a time.

        ONE bound for both waits, the caller's deadline: a full gate is a line, and
        the permit wait (in the gate's one line, on a future of the running loop: no worker
        thread, no polling, and no cancellation can leave it taken) and the start wait (``await
        anyio.sleep``) together run until ``until`` (monotonic), by default the caller's deadline; with
        neither, the caller waits until served. No permit by then, a start slot past it, or a deadline
        already gone before the gate is tried raises ``on_refuse(seconds waited at this gate)``,
        reserving nothing. ``wait=False`` tries once: a permit free now with nobody in line and a start
        slot open now, else the same error at once (a caller holding a place in another
        line must not wait here).

        LEASE: the permit's lease ends ``request_s`` (the request's own timeout) after the
        end of the waiting bound (the caller's deadline; with none, the reserved start); then the gate
        takes the permit back even if this holder never returns.

        HOLDER: ``holder`` is the credential the permit is held by (default: the running
        task, see ``Holder``). A blocking caller hands its own, so this block may be entered in one
        task and left in another (``upstreams.egress`` enters and leaves it through two portal calls).

        Yields a ``HoldHandle`` (None when re-entered). A request that never left (an exception
        registered with ``register_unsent``, or a cancel before the body) hands its reservation back,
        unless a response already arrived for it while it was held.
        Re-entrant per holder: inside an outer hold of the same guard by the same holder it is a no-op."""
        refuse_cache_only()
        holder = _holder(holder)
        if self.held(holder):
            yield None
            return
        t0 = time.monotonic()
        end = self._end(until, wait)
        refuse = lambda _away=0.0: on_refuse(time.monotonic() - t0)  # noqa: E731
        if wait and end <= t0:   # the deadline was gone before the gate was tried
            raise refuse()
        lease = await self.sema.atake(holder, end if wait else None, None)
        if lease is None:
            raise refuse()
        try:
            res = self.reserve(refuse, until=end if wait and end != math.inf else None)
            if not wait and res.wait > 0:
                self.refund(res)
                raise refuse()
            self._start_lease(lease, end, res.start, request_s)
            handle = HoldHandle(self.sema, lease, request_s, guard=self)
            token = _register_hold(handle)
            in_body = False
            try:
                if res.wait > 0:
                    await anyio.sleep(res.wait)
                in_body = True
                yield handle
            except BaseException as exc:
                if (not in_body or isinstance(exc, _UNSENT)) and not handle.sent:
                    self.refund(res)
                raise
            finally:
                _unregister_hold(handle, token)
        finally:
            self.sema.give_back(lease)

    def snapshot(self) -> dict:
        """A read-only view for the health block: the enforced numbers and how loaded they are now."""
        reclaim = getattr(self.sema, "reclaim_expired", None)
        if reclaim is not None:
            reclaim()   # a permit whose lease ran out is not in flight any more
        now = time.monotonic()
        with self.pace_lock:
            backlog = max(0.0, self.pace_state["next_at"] - now)
            used = [sum(1 for t in log if t > now - secs)
                    for (_, secs), log in zip(self.windows, self._win_logs)]
        return {
            "max_inflight": self.max_inflight,
            "in_flight": self.max_inflight - int(getattr(self.sema, "_value", self.max_inflight)),
            # the most requests this gate ever let run at once in this process (never above max_inflight)
            "peak_in_flight": int(getattr(self.sema, "peak", 0)),
            "min_interval_s": self.min_interval_s,
            "windows": [{"limit": n, "seconds": s, "used": u}
                        for (n, s), u in zip(self.windows, used)],
            "backlog_s": round(backlog, 2),
            "breaker_open": self.is_open(),
            # permits the gate took back from holders whose lease ran out
            "leases_reclaimed": int(getattr(self.sema, "reclaimed", 0)),
        }

    def pace_backlog_s(self) -> float:
        """How long the NEXT request would wait on the rate gate, read-only (no reservation). Lets a
        caller fast-fail at its own site (beside its breaker check) when the backlog is pathological,
        without tangling with the in-loop retry bookkeeping."""
        return max(0.0, self.pace_state["next_at"] - time.monotonic())

    @contextlib.asynccontextmanager
    async def aslot(self, on_refuse: Callable[[float], BaseException], *,
                    until: Optional[float] = None, request_s: Optional[float] = None):
        """Cancellation-safe concurrency-cap acquire (async): wait in the gate's one line, on a future
        of the running loop, until ``until`` (default the caller's deadline; none: until served) for a
        permit; if none comes in time, raise ``on_refuse(seconds waited)`` (the caller degrades to
        []/None). No cancellation (AnyIO's or asyncio's own) can leave the permit taken and no worker
        thread waits. The permit's lease ends ``request_s`` after the caller's deadline (with none,
        after it is taken; see ``ahold``); a deadline already past refuses at once. Guarantees release. (The sync ``slot`` was
        deleted 11-04, async migration step seven: its last caller, the sync OpenAlex egress, went
        with it.)"""
        refuse_cache_only()
        t0 = time.monotonic()
        end = self._end(until, True)
        if end <= t0:
            raise on_refuse(0.0)
        lease = await self.sema.atake(_holder(), end, None)
        if lease is None:
            raise on_refuse(time.monotonic() - t0)
        self._start_lease(lease, end, time.monotonic(), request_s)
        handle = HoldHandle(self.sema, lease, request_s, guard=self)
        token = _register_hold(handle)
        try:
            yield
        finally:
            _unregister_hold(handle, token)
            self.sema.give_back(lease)

    # ── circuit breaker ───────────────────────────────────────────────────────
    def is_open(self) -> bool:
        """True iff the circuit is currently open (recent consecutive failures). A non-probing read."""
        with self.lock:
            return time.time() < self.state["open_until"]

    def record_ok(self) -> None:
        """Reset the consecutive-failure streak after a success."""
        with self.lock:
            self.state["fails"] = 0

    def record_fail(self, exc: Optional[BaseException] = None, *, status: Optional[int] = None,
                    throttled: bool = False, settled: bool = False) -> bool:
        """Record one failure; open the circuit once ``break_after`` consecutive failures pile up.

        Only a failure that says the upstream is unhealthy is counted (``counts_against_upstream``):
        hand over what is known of the cause (the exception, the status, ``throttled`` for the
        upstream's own rate-limit answer, ``settled`` for an adapter's "not there"). A failure that
        is not counted leaves the streak as it was. A bare call (cause unknown) counts, except in cache-only
        mode, where nothing was asked. Returns whether it counted."""
        from omniseek.core import cache   # here, not above: cache imports this module
        if cache.cache_only():
            return False
        if not counts_against_upstream(exc, status=status, throttled=throttled, settled=settled):
            self._log.debug("%s: failure not counted by the breaker (the upstream answered: %s)",
                            self.name, status if status is not None else failure_status(exc))
            return False
        with self.lock:
            self.state["fails"] += 1
            if self.state["fails"] >= self.break_after:
                self.state["open_until"] = time.time() + self.break_for_s
                self.state["fails"] = 0
                self._log.warning("%s circuit OPEN for %.0fs (consecutive failures)",
                                  self.name, self.break_for_s)

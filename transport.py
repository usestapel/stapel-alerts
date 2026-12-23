"""Where a captured payload goes — and what happens when it cannot get there.

Topology, per the owner's ruling (2026-09-13): a microservice reports to the
alerts owner **by HTTP with a per-service API key**; a monolith calls the
store in process. Not the bus, in either case — the bus is the thing whose
failures this store is supposed to record, and a reporting path that dies
with it is a smoke detector wired to the burning fuse box.

So there are three layers, and each one exists because the one above it can
be unavailable:

1. **in-process** (owner mode) — a function call into ``services.record``.
2. **HTTP** (reporter mode) — ``POST {OWNER_URL}/alerts/api/v1/report`` with
   ``X-Service-Key``, one attempt per delivery.
3. **buffer + fallback** — when the owner cannot be reached (in owner mode:
   when the local store cannot write it), the payload is held in a bounded
   in-memory buffer and retried on the ``RETRY_BACKOFF``
   schedule (or with the next event); once the owner has been down for
   ``FALLBACK_AFTER_MINUTES``, the buffer is digested to the NOTIFY seam
   (Telegram by default), so a dead alert store is loud instead of silent.

Who calls this: the delivery worker (``_delivery``), never the caller of
``capture()`` — unless ``DELIVERY = "sync"``. The backoff is state on the
buffer ("no attempt before T"), not a sleep, so even the sync path never
waits out a schedule in a caller's thread.

The buffer is bounded and drops OLDEST first. A reporter that ran out of
memory holding alerts about an outage would be a second outage.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

logger = logging.getLogger(__name__)

REPORT_PATH = "/alerts/api/v1/report"
SERVICE_KEY_HEADER = "X-Service-Key"


def resolve_mode() -> str:
    """``"owner"`` or ``"reporter"`` for this process.

    ``MODE="auto"`` (the default) means: reporter if an ``OWNER_URL`` is
    configured, owner otherwise. A monolith therefore configures nothing, and
    a microservice configures the two settings it obviously must have anyway.
    """
    from .conf import alerts_settings

    mode = (alerts_settings.MODE or "auto").lower()
    if mode in ("owner", "reporter"):
        return mode
    return "reporter" if alerts_settings.OWNER_URL else "owner"


class _Buffer:
    """Bounded FIFO of payloads waiting for an owner that is not answering,
    and the retry state of the current outage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque = deque()
        self._dropped = 0
        #: When the owner first failed in the current outage. None = healthy.
        self.down_since: float | None = None
        #: When the last fallback digest was sent, so it is not re-sent per event.
        self.last_fallback: float = 0.0
        #: Consecutive failed attempts; indexes RETRY_BACKOFF.
        self.failures = 0
        #: No attempt before this (``_delivery._clock`` time). 0 = any time.
        self.next_attempt_at: float = 0.0
        #: The HTTP status of the last failed attempt; None = nothing answered.
        self.last_status: int | None = None
        #: A request body limit learned from a 413 (bytes); 0 = none seen.
        self.max_bytes: int = 0
        #: Delivered requests since the limit was last learned or grown.
        self.ok_streak: int = 0
        #: Why the last attempt kept events, when its HTTP status alone does
        #: not say it (a 207 that refused every event, events held for retry
        #: or for their size). None = the status says it.
        self.last_cause: str | None = None
        #: Events the receiver refused for good, not yet in a digest.
        self.refused_pending: int = 0
        self.refused_reasons: dict[str, int] = {}
        self.refused_recent: deque = deque(maxlen=10)
        #: When the last digest of refused events was sent (monotonic).
        self.last_refused_digest: float = 0.0
        #: The last attempt: a request refused as a whole; an event newly
        #: stored; why each event it kept was kept (``_held_key`` → reason).
        self.attempt_whole: bool = False
        self.attempt_stored: bool = False
        self.kept_reasons: dict = {}
        #: Events held one by one beside stored ones: ``_held_key`` →
        #: ``[first held at, attempts, next attempt at]`` (``_clock``).
        self.held: dict = {}
        #: Events parked, not yet in a digest.
        self.parked_pending: int = 0
        self.parked_reasons: dict[str, int] = {}
        self.parked_recent: deque = deque(maxlen=10)
        self.last_parked_digest: float = 0.0
        #: Owner mode: events one attempt took out to store, by ``id``. Nobody
        #: else attempts them; still counted as held until the attempt ends.
        self.taken: dict[int, dict] = {}
        #: Owner mode: events stored inside a caller's open transaction, in
        #: groups (``_Pending``) that its commit releases. Nobody else
        #: attempts them; held again when that transaction is over uncommitted.
        self.pending: list = []

    def take(self, events: list[dict]) -> None:
        with self._lock:
            for event in events:
                self.taken[id(event)] = event

    def untake(self, events: list[dict]) -> None:
        with self._lock:
            for event in events:
                self.taken.pop(id(event), None)

    def in_flight(self) -> int:
        """Events in caller transactions that are still tracked."""
        with self._lock:
            return sum(len(group.events) for group in self.pending)

    def push(self, payload: dict, maximum: int) -> int:
        """Append; return how many of the oldest were dropped to fit."""
        dropped = 0
        with self._lock:
            self._items.append(payload)
            while len(self._items) > maximum:
                self._items.popleft()
                self._dropped += 1
                dropped += 1
        return dropped

    def count_dropped(self, count: int) -> None:
        """Drops that happened before the buffer (a full delivery queue)."""
        with self._lock:
            self._dropped += count

    def drain(self) -> list[dict]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items

    def remove(self, events: list[dict]) -> None:
        """Take exactly these payloads (by identity) out of the buffer."""
        gone = {id(event) for event in events}
        with self._lock:
            self._items = deque(item for item in self._items if id(item) not in gone)

    def peek(self) -> list[dict]:
        """Everything not yet stored for good: held, being attempted, and
        stored in a caller's transaction that has not committed."""
        with self._lock:
            pending = [event for group in self.pending for event in group.events]
            return list(self._items) + list(self.taken.values()) + pending

    def __len__(self) -> int:
        with self._lock:
            pending = sum(len(group.events) for group in self.pending)
            return len(self._items) + len(self.taken) + pending

    def held_count(self) -> int:
        """Events waiting for an attempt (neither taken nor pending)."""
        with self._lock:
            return len(self._items)

    @property
    def dropped(self) -> int:
        return self._dropped

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._dropped = 0
            self.down_since = None
            self.last_fallback = 0.0
            self.failures = 0
            self.next_attempt_at = 0.0
            self.last_status = None
            self.max_bytes = 0
            self.ok_streak = 0
            self.last_cause = None
            self.refused_pending = 0
            self.refused_reasons = {}
            self.refused_recent.clear()
            self.last_refused_digest = 0.0
            self.attempt_whole = False
            self.attempt_stored = False
            self.kept_reasons = {}
            self.held = {}
            self.parked_pending = 0
            self.parked_reasons = {}
            self.parked_recent.clear()
            self.last_parked_digest = 0.0
            self.taken = {}
            self.pending = []

    def after_fork(self) -> None:
        """A forked child: a fresh lock, and none of the parent's backlog."""
        self._lock = threading.Lock()
        self.reset()


buffer = _Buffer()

#: Serialises the buffer's bookkeeping. Never held across a database call or
#: a network call that a request thread waits for: the owner mode takes its
#: events under it, stores without it and records the outcome under it again;
#: the reporter holds it across its POST, and a sync capture that finds it
#: taken only holds its event (``send``).
_report_lock = threading.Lock()


#: The most events one ``DELIVERY = "sync"`` capture attempts: the new
#: ones first, then the oldest held. The rest wait for the next attempt.
SYNC_MAX_EVENTS = 10

#: The longest an owner-mode store waits for a row lock (PostgreSQL), in
#: milliseconds. Longer means another transaction holds the row: the event
#: is held and goes again later.
STORE_LOCK_TIMEOUT_MS = 500

#: Seconds after which an event stored in a caller's transaction that never
#: ended (its thread is stuck) is held again for anyone to attempt. A dead
#: thread's events are held again at once.
IN_FLIGHT_STALE_SECONDS = 300.0


def send(payload: dict) -> bool:
    """Deliver one payload in the caller's thread (``DELIVERY = "sync"``).

    Returns whether it reached a store. Inside a backoff window it is only
    held; at most ``SYNC_MAX_EVENTS`` events are attempted per call. Never
    waits for another thread's delivery: a reporter mid-POST in another
    thread means this payload is held for the next attempt.
    """
    return deliver([payload], respect_backoff=True, limit=SYNC_MAX_EVENTS, wait=False)


def deliver(
    payloads: list[dict],
    *,
    respect_backoff: bool,
    force: bool = False,
    limit: int | None = None,
    wait: bool = True,
) -> bool:
    """Route *payloads* to the store this process is configured for.

    ``force`` (``flush()``, the exit flush) attempts every held event, also
    one inside its own step of ``RETRY_BACKOFF``. ``limit`` bounds how many
    events this call attempts. ``wait=False``: a reporter does not wait for
    another thread's attempt, it holds *payloads* instead."""
    if resolve_mode() == "owner":
        return _store(payloads, respect_backoff=respect_backoff, force=force, limit=limit)
    return _report(payloads, respect_backoff=respect_backoff, force=force, limit=limit, wait=wait)


#: SQLSTATEs of a statement that waited out a row lock or lost a deadlock:
#: another transaction holds the row, the store itself is fine.
_LOCK_CONFLICT_STATES = frozenset({"55P03", "40P01"})
#: SQLSTATEs of a ProgrammingError that means the schema is missing (before
#: ``migrate``): undefined table, undefined column, undefined schema.
_SCHEMA_MISSING_STATES = frozenset({"42P01", "42703", "3F000"})
_SCHEMA_MISSING_TEXT = re.compile(
    r"no such (table|column)|does not exist|closed database", re.IGNORECASE
)


def _sqlstate(exc: BaseException) -> str | None:
    """The SQLSTATE of a database error (psycopg 3 or 2), if it carries one."""
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        state = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        if isinstance(state, str) and state:
            return state
        current = current.__cause__ or current.__context__
    return None


def _lock_conflict(exc: BaseException) -> bool:
    return _sqlstate(exc) in _LOCK_CONFLICT_STATES


def _unreachable(exc: BaseException) -> bool:
    """Whether a store failure says the store cannot write anything now (the
    database unreachable or restarting, its schema missing, the caller's
    transaction broken), not that one event is bad or one row is locked."""
    from django.db import InterfaceError, OperationalError, ProgrammingError
    from django.db.transaction import TransactionManagementError

    if _lock_conflict(exc):
        return False
    if isinstance(exc, (OperationalError, InterfaceError, TransactionManagementError)):
        return True
    if isinstance(exc, ProgrammingError):
        state = _sqlstate(exc)
        if state is not None:
            return state in _SCHEMA_MISSING_STATES
        return bool(_SCHEMA_MISSING_TEXT.search(str(exc)))
    return False


def _caller_transaction():
    """The connection the store writes on, when this thread is inside an
    atomic block on it (a ``DELIVERY = "sync"`` capture in a request
    transaction); else None."""
    try:
        connection = _store_connection()
        return connection if connection.in_atomic_block else None
    except Exception:
        return None


def _store_connection():
    from django.db import router, transaction

    from .models import ErrorEvent

    return transaction.get_connection(router.db_for_write(ErrorEvent))


class _Token:
    """One caller transaction, as far as its pending groups are concerned."""

    __slots__ = ("drained",)

    def __init__(self) -> None:
        self.drained = False


class _Pending:
    """Events stored inside one caller transaction at one savepoint depth.

    It is its own ``on_commit`` hook: Django runs it once the transaction
    commits, and forgets it with a rolled-back savepoint or transaction. So
    while the transaction is open, the hook still being in the connection's
    ``run_on_commit`` says the events may yet commit; the hook gone, or the
    transaction over without the hook having run, says they will not.
    """

    __slots__ = (
        "events", "untracked", "thread", "connection", "sids", "token", "since",
        "released", "expired",
    )

    def __init__(self, connection, token: _Token) -> None:
        self.events: list[dict] = []
        #: Events stored here but not tracked (the in-flight bound was
        #: reached): counted as dropped if the transaction does not commit.
        self.untracked = 0
        self.thread = threading.current_thread()
        self.connection = connection
        self.sids = tuple(connection.savepoint_ids)
        self.token = token
        self.since = time.monotonic()
        self.released = False
        #: Held again before its transaction ended (stale, or its thread died).
        self.expired = False

    def __call__(self) -> None:
        try:
            _committed(self)
        except Exception:  # pragma: no cover - never fail the host's commit
            logger.debug("alerts: releasing committed events failed", exc_info=True)

    def live(self) -> bool:
        """Called by the owning thread: may these events still commit?"""
        connection = self.connection
        if not connection.in_atomic_block:
            return False
        try:
            return any(entry[1] is self for entry in connection.run_on_commit)
        except Exception:  # pragma: no cover - an unknown Django layout
            return True


def _committed(group: _Pending) -> None:
    """The caller's transaction committed: its events are stored for good.
    Then, outside any transaction now, the held events get one bounded
    attempt, once per transaction."""
    with _report_lock:
        group.released = True
        with buffer._lock:
            if group in buffer.pending:
                buffer.pending.remove(group)
        if group.expired:
            buffer.remove(group.events)
        _forget_released()
        drain = not group.token.drained and buffer.held_count() > 0
        group.token.drained = True
    if drain:
        _store_outside([], respect_backoff=True, limit=SYNC_MAX_EVENTS, committing=group.token)


def _reclaim(maximum: int, committing: _Token | None = None) -> None:
    """Hold again what will not commit: this thread's groups whose
    transaction or savepoint is over without the commit hook, any thread's
    group past ``IN_FLIGHT_STALE_SECONDS`` or whose thread died. Caller holds
    ``_report_lock``. Bookkeeping only, no database call."""
    from ._delivery import record_dropped

    if not buffer.pending:
        return
    me = threading.current_thread()
    now = time.monotonic()
    back: list[_Pending] = []
    for group in list(buffer.pending):
        if group.released:
            continue
        if group.thread is me:
            if committing is not None and group.token is committing:
                continue
            if group.live():
                continue
        elif group.thread.is_alive() and now - group.since <= IN_FLIGHT_STALE_SECONDS:
            continue
        back.append(group)
    if not back:
        return
    with buffer._lock:
        for group in back:
            if group in buffer.pending:
                buffer.pending.remove(group)
    lost = 0
    for group in back:
        group.expired = True
        _hold(group.events, maximum)
        lost += group.untracked
    record_dropped("buffer_full", lost)


def _track(stored: list[dict], connection, maximum: int) -> None:
    """Remember events stored in the caller's open transaction until it ends.
    Caller holds ``_report_lock``."""
    from django.db import transaction

    me = threading.current_thread()
    sids = tuple(connection.savepoint_ids)
    group = token = None
    for candidate in buffer.pending:
        if candidate.thread is me and candidate.connection is connection and not candidate.released:
            token = candidate.token
            if candidate.sids == sids:
                group = candidate
    if group is None:
        group = _Pending(connection, token or _Token())
        transaction.on_commit(group, using=connection.alias, robust=True)
        with buffer._lock:
            buffer.pending.append(group)
    room = max(0, maximum - buffer.in_flight())
    with buffer._lock:
        group.events.extend(stored[:room])
    group.untracked += len(stored) - min(len(stored), room)


def _store(
    payloads: list[dict], *, respect_backoff: bool, force: bool = False, limit: int | None = None
) -> bool:
    """Owner mode: store in process; what the store cannot write now is held
    and retried as a reporter holds what its owner did not store (a missing
    table before ``migrate``, a database restarting).

    The first failure that says the store is unreachable (``_unreachable``)
    holds the rest of the attempt whole and marks the store down, so an
    outage costs one store call per backoff step. A failure of one event
    alone, or a row lock waited out (``STORE_LOCK_TIMEOUT_MS``), does not stop
    the others.

    Inside a caller's transaction only *payloads* are stored, in that
    transaction, and they count as held until it commits; nothing else is
    attempted there (``_store_inside``)."""
    caller = _caller_transaction()
    if caller is not None:
        return _store_inside(payloads, caller, respect_backoff=respect_backoff)
    return _store_outside(payloads, respect_backoff=respect_backoff, force=force, limit=limit)


def _store_outside(
    payloads: list[dict],
    *,
    respect_backoff: bool,
    force: bool = False,
    limit: int | None = None,
    committing: _Token | None = None,
) -> bool:
    """Outside any caller transaction: *payloads* and the held events, each
    in a transaction of its own. The events attempted are taken out under
    the lock, stored without it, and the outcome is recorded under it."""
    from ._delivery import _clock
    from .conf import alerts_settings

    maximum = int(alerts_settings.BUFFER_MAX)
    with _report_lock:
        _reclaim(maximum, committing)
        _hold(payloads, maximum)
        if respect_backoff and _clock() < buffer.next_attempt_at:
            return False
        batch = buffer.drain()
        due, waiting, early = _due(batch, force=force)
        due, deferred = _bound(due, payloads, limit)
        left = {id(event) for event in waiting + deferred}
        for event in batch:
            if id(event) in left:
                buffer.push(event, maximum)
        buffer.take(due)
    try:
        outcome = _store_locally(due)
    except BaseException:
        with _report_lock:
            buffer.untake(due)
            _hold(due, maximum)
        raise
    with _report_lock:
        buffer.untake(due)
        delivered = _settle_store(due, outcome, maximum, early) and not left
    _maybe_digest_parked()
    if not delivered:
        _maybe_fallback()
    return delivered


def _store_inside(payloads: list[dict], caller, *, respect_backoff: bool) -> bool:
    """A capture inside the caller's open transaction: its own events are
    stored there, in a savepoint each, with the lock wait bounded; nothing
    held is attempted. They stay counted as held until the transaction
    commits (``_Pending``)."""
    from ._delivery import _clock
    from .conf import alerts_settings

    maximum = int(alerts_settings.BUFFER_MAX)
    with _report_lock:
        _reclaim(maximum)
        if (respect_backoff and _clock() < buffer.next_attempt_at) or caller.needs_rollback:
            # Inside a backoff window, or in a transaction that must roll
            # back (nothing can be written in it): only held.
            _hold(payloads, maximum)
            return False
    if not payloads:
        return True
    try:
        outcome = _store_locally(payloads)
    except BaseException:
        with _report_lock:
            _hold(payloads, maximum)
        raise
    with _report_lock:
        failed = {id(event) for event in outcome[0]}
        stored = [event for event in payloads if id(event) not in failed]
        if stored:
            _track(stored, caller, maximum)
        delivered = _settle_store(payloads, outcome, maximum, frozenset())
    _maybe_digest_parked()
    if not delivered:
        _maybe_fallback()
    return delivered


def _settle_store(due: list[dict], outcome, maximum: int, early) -> bool:
    """Record one store attempt's outcome. Caller holds ``_report_lock``."""
    failed, stored, unreachable = outcome[0], outcome[1], outcome[2]
    buffer.kept_reasons = dict(outcome[3]) if len(outcome) > 3 else {}
    buffer.last_cause = None
    buffer.attempt_stored = bool(stored)
    buffer.attempt_whole = unreachable is not None
    if unreachable is not None:
        buffer.last_cause = (
            f"the local alert store is unreachable ({type(unreachable).__name__}); "
            f"{len(failed)} event(s) held for retry"
        )
        logger.warning(
            "alerts: the local alert store is unreachable (%s: %s); %d event(s) held for retry",
            type(unreachable).__name__, str(unreachable).strip()[:200], len(failed),
        )
    elif failed:
        buffer.last_cause = (
            f"the local alert store did not store {len(failed)} event(s); held for retry"
        )
    return _dispose(due, due, failed, [], maximum, early)


def _bound(due: list[dict], payloads: list[dict], limit: int | None):
    """``(attempt, deferred)``: at most *limit* of *due*, the new *payloads*
    first, then the oldest; the rest is deferred, not attempted."""
    if limit is None or len(due) <= limit:
        return due, []
    new = {id(p) for p in payloads}
    room = max(0, limit - sum(1 for event in due if id(event) in new))
    attempt, deferred = [], []
    for event in due:
        if id(event) in new:
            attempt.append(event)
        elif room > 0:
            attempt.append(event)
            room -= 1
        else:
            deferred.append(event)
    return attempt, deferred


def _store_locally(payloads: list[dict]):
    """``(failed, stored, unreachable, reasons)``: *unreachable* is the error
    that stopped the attempt (everything from that event on is in *failed*);
    *reasons* says why each failed event was kept (``_held_key`` → reason).

    Each event is stored in a transaction of its own, or a savepoint inside
    the caller's, with its lock wait bounded (``_record_bounded``): a failed
    store leaves the caller's transaction usable."""
    from .conf import alerts_settings

    # The ids were minted in this process: it is their source.
    source = alerts_settings.SERVICE or "unknown"
    failed: list[dict] = []
    stored: list[dict] = []
    reasons: dict = {}
    for index, payload in enumerate(payloads):
        try:
            _record_bounded(payload, source)
        except Exception as exc:
            if _unreachable(exc):
                rest = payloads[index:]
                for event in rest:
                    reasons[_held_key(event)] = "store_failed"
                return failed + rest, stored, exc, reasons
            if _lock_conflict(exc):
                logger.warning("alerts: local store waited out a row lock; the event is held")
            else:
                logger.warning("alerts: local store failed", exc_info=True)
            failed.append(payload)
            reasons[_held_key(payload)] = "store_failed"
        else:
            stored.append(payload)
    return failed, stored, None, reasons


def _record_bounded(payload: dict, source: str):
    """``services.record`` in a savepoint (or a transaction) of its own,
    waiting at most ``STORE_LOCK_TIMEOUT_MS`` for a row lock on PostgreSQL.

    The bound is ``SET LOCAL``-scoped to that savepoint: restored before it
    is released, undone with it when the store fails, so it never reaches a
    statement of the caller's."""
    from django.db import transaction

    from . import services

    connection = _store_connection()
    inside = connection.in_atomic_block
    with transaction.atomic(using=connection.alias):
        previous = _bound_lock_wait(connection)
        result = services.record(**_as_record_kwargs(payload), source=source)
        if inside and previous is not None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('lock_timeout', %s, true)", [previous])
    return result


def _bound_lock_wait(connection) -> str | None:
    """Set this transaction's ``lock_timeout``; return the previous one.
    None when the database has no such setting (not PostgreSQL)."""
    if connection.vendor != "postgresql":
        return None
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT previous, set_config('lock_timeout', %s, true) "
            "FROM (SELECT current_setting('lock_timeout') AS previous OFFSET 0) AS current",
            [f"{int(STORE_LOCK_TIMEOUT_MS)}ms"],
        )
        return cursor.fetchone()[0]


def _as_record_kwargs(payload: dict) -> dict:
    """The report wire shape, mapped onto ``services.record``'s signature.

    One place, used by the in-process path and by the HTTP endpoint, so the
    two can never diverge into two definitions of what an event is.
    """
    from django.utils.dateparse import parse_datetime

    occurred_at = payload.get("occurred_at")
    if isinstance(occurred_at, str):
        occurred_at = parse_datetime(occurred_at)
    return {
        "trace": payload.get("trace", "") or "",
        "message": payload.get("message", "") or "",
        "service": payload.get("service", "") or "",
        "level": payload.get("level", "error") or "error",
        "kind": payload.get("kind", "manual") or "manual",
        "environment": payload.get("environment", "production") or "production",
        "release": payload.get("release", "") or "",
        "context": payload.get("context") or {},
        "request_path": payload.get("request_path", "") or "",
        "trace_id": payload.get("trace_id", "") or "",
        "user_id": payload.get("user_id") or None,
        "occurrences": int(payload.get("occurrences", 1) or 1),
        "exc_class": payload.get("exc_class", "") or "",
        "occurred_at": occurred_at,
        "event_id": payload.get("event_id") or None,
    }


def _report(
    payloads: list[dict],
    *,
    respect_backoff: bool,
    force: bool = False,
    limit: int | None = None,
    wait: bool = True,
) -> bool:
    """Reporter mode: try the owner once, with everything the buffer holds.

    The batch goes up in chunks of the receiver's ``MAX_BATCH``; the first
    chunk refused as a whole stops the attempt and it and everything after
    it go back into the buffer, in order, the owner marked down. Events the
    receiver kept one by one while it stored others do not mark it down
    (``_park_overdue``). ``wait=False`` (a sync capture): when another
    thread is mid-attempt, *payloads* are only held.
    """
    from ._delivery import _clock
    from .conf import alerts_settings
    from .serializers import MAX_BATCH

    maximum = int(alerts_settings.BUFFER_MAX)
    if not _report_lock.acquire(blocking=wait):
        _hold(payloads, maximum)
        return False
    try:
        _hold(payloads, maximum)
        if respect_backoff and _clock() < buffer.next_attempt_at:
            return False

        batch = buffer.drain()
        due, waiting, early = _due(batch, force=force)
        due, deferred = _bound(due, payloads, limit)
        undelivered = _send(due, MAX_BATCH) if due else []
        delivered = _dispose(batch, due, undelivered, waiting + deferred, maximum, early)
    finally:
        _report_lock.release()
    _maybe_digest_refused()
    _maybe_digest_parked()
    if not delivered:
        _maybe_fallback()
    return delivered


def _due(batch: list[dict], *, force: bool = False):
    """``(due, waiting, early)``: the events to attempt now, the events held
    one by one whose next step of ``RETRY_BACKOFF`` has not come yet, and —
    with *force*, which attempts those too — the keys attempted early."""
    from ._delivery import _clock

    now = _clock()
    due, waiting, early = [], [], set()
    for event in batch:
        state = buffer.held.get(_held_key(event))
        if state is not None and now < state[2]:
            if force:
                due.append(event)
                early.add(_held_key(event))
            else:
                waiting.append(event)
        else:
            due.append(event)
    return due, waiting, early


def _dispose(batch, due, undelivered, waiting, maximum: int, early=frozenset()) -> bool:
    """Put back what is still held, in the order of *batch*, and move the
    owner's state. True when nothing is held."""
    if not due:
        keep = waiting
    elif not undelivered:
        _mark_up()
        keep = waiting
    elif buffer.attempt_stored and not buffer.attempt_whole:
        # Only events kept one by one, beside events this store took: the
        # owner is up and healthy events wait for no backoff. Each kept event
        # goes again on its own step of RETRY_BACKOFF and is parked once its
        # bounds are spent.
        _mark_up()
        keep = _park_overdue(undelivered, early) + waiting
    else:
        _mark_down()
        _schedule_retry()
        keep = undelivered + waiting
    kept = {id(event) for event in keep}
    for item in batch:
        if id(item) in kept:
            buffer.push(item, maximum)
    _forget_released()
    return not keep


def _send(batch: list[dict], chunk_size: int) -> list[dict]:
    """POST *batch* in chunks; return what is still undelivered, in order.

    A refusal of the request as a whole (any 4xx or 5xx, no answer, a 2xx
    that is not a readable 202/207) stops the attempt: that chunk and
    everything after it are held. It is no proof of which event is bad: an
    outage that starts or ends mid-attempt, or one misconfigured replica,
    refuses healthy events too.

    A 413 is a body limit between us and the store: a request of several
    events is halved (``_shrink``) and sent again; an event refused alone
    for its size is held and the attempt goes on without it, uncut (the
    limit may be a proxy reload). A body at ``MIN_BATCH_BYTES`` refused with
    413 is a refusal of everything.

    An addressed answer (207) is settled per event (``_settle``).

    Sets ``buffer.attempt_whole`` (a request was refused as a whole),
    ``buffer.attempt_stored`` (some answer newly stored an event) and
    ``buffer.kept_reasons`` (why each kept event was kept).
    """
    sent = 0
    kept: list[dict] = []
    buffer.last_cause = None
    buffer.attempt_stored = False
    buffer.attempt_whole = False
    buffer.kept_reasons = {}
    held_for_size = 0
    while sent < len(batch):
        limit = _batch_limit()
        count, chunk = _next_chunk(batch, sent, chunk_size, limit)
        answer = _post(chunk)
        if not answer:
            body = _body_bytes(chunk)
            if buffer.last_status == 413 and body > MIN_BATCH_BYTES:
                buffer.ok_streak = 0
                if count > 1:
                    _shrink(limit, body)
                    continue
                kept.append(batch[sent])
                _note_reason(batch[sent], "413")
                sent += 1
                held_for_size += 1
                buffer.last_cause = (
                    f"a body limit in front of the alert store refuses {held_for_size} "
                    "event(s) sent alone (HTTP 413); they are held, uncut: raise the "
                    "proxy's limit, or lower BATCH_MAX_BYTES to it"
                )
                continue
            buffer.last_cause = None
            buffer.attempt_whole = True
            return kept + batch[sent:]
        _delivered_request()
        if not isinstance(answer, _Answer) or answer.accepted > 0:
            buffer.attempt_stored = True
        if isinstance(answer, _Answer):
            settled = _settle(batch[sent:sent + count], answer)
            if settled is None:
                buffer.attempt_whole = True
                buffer.last_status = 207
                buffer.last_cause = (
                    "the alert store refuses every event of a batch by id (HTTP 207); "
                    "held: a refusal of all of them says how the store is configured, "
                    "not that the events are bad"
                )
                return kept + batch[sent:]
            if settled:
                buffer.last_cause = _retry_cause(answer, settled)
            kept += settled
        sent += count
    return kept


#: The smallest body a 413 halves the limit to. A request this small that is
#: still refused with 413 is held like any other refusal.
MIN_BATCH_BYTES = 8192
#: Delivered requests after which a limit learned from a 413 doubles again,
#: back up to ``BATCH_MAX_BYTES`` (where it is forgotten).
RECOVER_AFTER = 8
_BODY_OVERHEAD = len(b'{"events": []}')
_SEPARATOR = len(b", ")


def _configured_limit() -> int:
    from .conf import alerts_settings

    return max(MIN_BATCH_BYTES, int(alerts_settings.BATCH_MAX_BYTES or 0))


def _batch_limit() -> int:
    configured = _configured_limit()
    learned = buffer.max_bytes
    return min(configured, learned) if learned else configured


def _shrink(limit: int, body: int) -> None:
    """A request of *body* bytes got a 413: halve the limit, not below the floor."""
    buffer.max_bytes = max(MIN_BATCH_BYTES, min(limit, body) // 2)
    buffer.ok_streak = 0


def _delivered_request() -> None:
    """A request was answered with a 2xx: a learned limit grows back.

    Multiplicative: after ``RECOVER_AFTER`` delivered requests the limit
    doubles, and once it reaches ``BATCH_MAX_BYTES`` it is forgotten. A
    proxy that still has the limit answers 413 again and the limit halves
    again; nothing is dropped either way.
    """
    if not buffer.max_bytes:
        return
    buffer.ok_streak += 1
    if buffer.ok_streak < RECOVER_AFTER:
        return
    buffer.ok_streak = 0
    grown = buffer.max_bytes * 2
    buffer.max_bytes = 0 if grown >= _configured_limit() else grown


def _event_bytes(event: dict) -> int:
    try:
        return len(json.dumps(event, allow_nan=False).encode("utf-8"))
    except Exception:
        return len(json.dumps(_safe_event(event), allow_nan=False).encode("utf-8"))


def _body_bytes(chunk: list[dict]) -> int:
    return _BODY_OVERHEAD + sum(_event_bytes(e) for e in chunk) + _SEPARATOR * max(0, len(chunk) - 1)


def _next_chunk(batch: list[dict], start: int, chunk_size: int, limit: int):
    """``(count, events)``: the events from *start* whose body fits *limit*
    bytes, at most *chunk_size* of them, at least one.

    An event that does not fit *limit* alone goes alone, uncut, as long as it
    fits ``BATCH_MAX_BYTES``: a limit learned from a 413 may be temporary and
    never costs an event its data. Only an event bigger than
    ``BATCH_MAX_BYTES`` itself is sent as its ``fit_event`` copy, cut to that.
    """
    events: list[dict] = []
    size = _BODY_OVERHEAD
    for event in batch[start:start + chunk_size]:
        cost = _event_bytes(event) + (_SEPARATOR if events else 0)
        if events and size + cost > limit:
            break
        if not events and size + cost > limit:
            configured = _configured_limit()
            if size + cost > configured:
                return 1, [fit_event(event, configured - _BODY_OVERHEAD)]
            return 1, [event]
        events.append(event)
        size += cost
    return len(events), events


#: The fields ``fit_event`` halves, in order, after the trace and the
#: message got their first pass.
_LAST_RESORT_FIELDS = ("trace", "message", "request_path")
#: ``fit_event`` halves a text no shorter than this.
_FIT_FLOOR_CHARS = 32


def fit_event(event: dict, limit: int) -> dict:
    """A copy of *event* whose encoding is at most *limit* bytes.

    The rule, in order, each step only while the event is still too big:
    the trace is cut to what the store keeps of it (``services.MAX_TRACE``,
    so nothing stored changes); the context is walked again under a halving
    character budget (keys, redaction and ``"<truncated>"`` markers kept);
    the trace and the message are halved down to 256 characters, head kept,
    marked ``"<truncated>"``; then the trace, the message and the
    ``request_path`` down to 32; then the context is one marker. The
    ``event_id`` is untouched, so a re-delivery of the cut copy is still the
    same event. Every other text field is bounded at capture
    (``wire_event``), so any event fits ``MIN_BATCH_BYTES`` after this.
    """
    from .services import MAX_TRACE

    if _event_bytes(event) <= limit:
        return event
    event = dict(event)
    if len(event.get("trace") or "") > MAX_TRACE:
        event["trace"] = event["trace"][:MAX_TRACE]
    budget = JSON_SAFE_MAX_CHARS
    context = event.get("context") or {}
    while _event_bytes(event) > limit and budget > 64 and context:
        budget //= 2
        event["context"] = json_safe(context, max_chars=budget)
    for floor, fields in ((256, ("trace", "message")), (_FIT_FLOOR_CHARS, _LAST_RESORT_FIELDS)):
        for field in fields:
            while _event_bytes(event) > limit and len(event.get(field) or "") > floor:
                text = event[field]
                event[field] = text[: len(text) // 2] + TRUNCATED
    if _event_bytes(event) > limit and context:
        event["context"] = {TRUNCATED: TRUNCATED}
    return event


#: The reasons a receiver may refuse an event FOR GOOD. A closed list, and
#: each reason is checked by the library's own code on the event alone, never
#: by a host's serializer or settings. A refusal for any other reason is kept
#: and sent again.
FINAL_REASONS = frozenset({"invalid"})


def _settle(chunk: list[dict], answer: "_Answer") -> list[dict] | None:
    """Apply an addressed answer to the chunk it answers; return what to keep.

    An event is dropped only when the answer refuses it with a reason in
    ``FINAL_REASONS`` AND the same answer newly stored another event of the
    chunk (``accepted``) AND it states the reporter's own ``WIRE_SCHEMA``. A
    duplicate, an ignored event or one held for retry is no evidence of a
    healthy receiver, and another schema is another rule: without both, a
    refused event is kept like any other. None — hold the chunk whole — when
    the answer names every event and refuses one for good: a receiver that
    takes nothing from a healthy reporter is telling how it is configured,
    not which event is bad. Only ids that are in *chunk* count: an answer
    cannot drop anything else.
    """
    from .serializers import WIRE_SCHEMA

    final = {}
    kept = []
    unnamed = 0
    for event in chunk:
        event_id = event.get("event_id")
        if event_id and event_id in answer.refused:
            reason = answer.refused[event_id]
            if reason in FINAL_REASONS:
                final[event_id] = (reason, event)
            kept.append(event)
            _note_reason(event, reason)
        elif event_id and event_id in answer.retry:
            kept.append(event)
            _note_reason(event, answer.retry[event_id])
        else:
            unnamed += 1
    if final and not unnamed:
        return None
    if final and answer.accepted > 0 and answer.schema == WIRE_SCHEMA:
        _drop_refused(final)
        kept = [event for event in kept if event.get("event_id") not in final]
    return kept


def _held_key(event: dict):
    return event.get("event_id") or id(event)


def _note_reason(event: dict, reason: str) -> None:
    buffer.kept_reasons[_held_key(event)] = str(reason or "unknown")


def _park_overdue(kept: list[dict], early=frozenset()) -> list[dict]:
    """Count an attempt for each event kept one by one beside stored events,
    schedule its next one; park those past both bounds; return the rest, in
    order.

    An event held this way goes again only on its own step of
    ``RETRY_BACKOFF`` (``_due``), so its attempts are spaced by the
    schedule. Parked: out of the retry loop, counted
    (``alerts_dropped_total{reason="parked_<reason>"}``) and named once in a
    digest. Only after ``PARK_AFTER_ATTEMPTS`` such attempts AND
    ``PARK_AFTER_MINUTES`` since the first, so neither a burst of captures
    nor one slow hour parks an event on its own; 0 for either never parks.
    An attempt made before the event's step (*early*: a flush) counts nothing
    and keeps its schedule.
    """
    from ._delivery import _clock
    from .conf import alerts_settings

    attempts = int(alerts_settings.PARK_AFTER_ATTEMPTS or 0)
    minutes = float(alerts_settings.PARK_AFTER_MINUTES or 0)
    backoff = [float(step) for step in (alerts_settings.RETRY_BACKOFF or [])]
    now = _clock()
    keep, parked = [], []
    for event in kept:
        if _held_key(event) in early and _held_key(event) in buffer.held:
            keep.append(event)
            continue
        state = buffer.held.setdefault(_held_key(event), [now, 0, now])
        state[1] += 1
        state[2] = now + (backoff[min(state[1], len(backoff)) - 1] if backoff else 0.0)
        if attempts > 0 and minutes > 0 and state[1] >= attempts and now - state[0] >= minutes * 60:
            parked.append(event)
        else:
            keep.append(event)
    if parked:
        _park(parked)
    return keep


def _park(parked: list[dict]) -> None:
    from ._delivery import record_dropped

    by_reason: dict[str, int] = {}
    for event in parked:
        key = _held_key(event)
        reason = buffer.kept_reasons.get(key, "unknown")
        by_reason[reason] = by_reason.get(reason, 0) + 1
        buffer.parked_recent.append((reason, event))
        buffer.held.pop(key, None)
    for reason, count in by_reason.items():
        record_dropped(f"parked_{reason}", count)
        buffer.parked_reasons[reason] = buffer.parked_reasons.get(reason, 0) + count
    buffer.parked_pending += len(parked)
    logger.warning(
        "alerts: parked %d event(s) the alert store kept refusing while it stored others (%s)",
        len(parked), ", ".join(f"{r}: {n}" for r, n in sorted(by_reason.items())),
    )


def _forget_released() -> None:
    """Drop the retry state of events no longer held."""
    if not buffer.held:
        return
    live = {_held_key(event) for event in buffer.peek()}
    buffer.held = {key: state for key, state in buffer.held.items() if key in live}


def _retry_cause(answer: "_Answer", kept: list[dict]) -> str:
    reasons: dict[str, int] = {}
    for event in kept:
        event_id = event.get("event_id")
        reason = answer.retry.get(event_id) or answer.refused.get(event_id) or "unknown"
        reasons[reason] = reasons.get(reason, 0) + 1
    named = ", ".join(f"{r}: {n}" for r, n in sorted(reasons.items()))
    return f"the alert store did not store {len(kept)} event(s) ({named}); held for retry"


class _Answer:
    """What an answer said: individual events by ``event_id`` → reason, how
    many events it newly stored, and the wire schema it validates by."""

    __slots__ = ("refused", "retry", "accepted", "schema")

    def __init__(
        self,
        refused: dict | None = None,
        retry: dict | set | None = None,
        *,
        accepted: int = 0,
        schema: int | None = None,
    ):
        self.refused = refused or {}
        retry = retry or {}
        self.retry = retry if isinstance(retry, dict) else {r: "unknown" for r in retry}
        self.accepted = accepted
        self.schema = schema


def _count(value) -> int:
    """A count from an answer's body: a non-negative int, else 0."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return 0


def _schema(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


_ANSWER_LISTS = ("refused_events", "retry_events")


def _read_answer(status: int, response) -> "_Answer | None":
    """What a 2xx answer means for the chunk; None = hold the chunk whole.

    ``202`` — every event was disposed of, in every receiver version (0.5.2
    answers ``{accepted, ignored, unstorable}``): delivered, whatever its
    body says or whether it can be read at all; ``accepted`` is read when it
    can be. ``207`` — some events carry
    an outcome; only a body that reads whole, with both lists, every entry an
    object with an ``event_id``, is acted on. Anything else (a cut body, a
    proxy's page, a list missing, a status no receiver answers) is no
    evidence that anything was stored, and re-sending is safe: the ledger
    makes a second arrival a duplicate.
    """
    if status == 202:
        try:
            body = json.loads(response.read())
        except Exception:
            body = None
        if not isinstance(body, dict):
            return _Answer()
        return _Answer(accepted=_count(body.get("accepted")), schema=_schema(body.get("schema")))
    if status != 207:
        return None
    try:
        body = json.loads(response.read())
    except Exception:
        return None
    if not isinstance(body, dict):
        return None
    named: dict[str, dict] = {key: {} for key in _ANSWER_LISTS}
    for key in _ANSWER_LISTS:
        entries = body.get(key)
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("event_id"):
                return None
            named[key][str(entry["event_id"])] = str(entry.get("reason") or "unknown")
    return _Answer(
        refused=named["refused_events"],
        retry=named["retry_events"],
        accepted=_count(body.get("accepted")),
        schema=_schema(body.get("schema")),
    )


#: Seconds between two WARNINGs about refused events; the count is carried.
REFUSAL_WARNING_INTERVAL = 60.0
_refusal_warning = {"at": None, "count": 0, "reasons": {}}


def _drop_refused(refused: dict) -> None:
    """Count events the receiver refused for good, warn (throttled), and keep
    them for the next digest (``_maybe_digest_refused``)."""
    from ._delivery import record_dropped

    by_reason: dict[str, int] = {}
    for reason, event in refused.values():
        by_reason[reason] = by_reason.get(reason, 0) + 1
        buffer.refused_recent.append(event)
    for reason, count in by_reason.items():
        record_dropped(f"refused_{reason}", count)
        buffer.refused_reasons[reason] = buffer.refused_reasons.get(reason, 0) + count
    buffer.refused_pending += len(refused)

    state = _refusal_warning
    state["count"] += len(refused)
    for reason, count in by_reason.items():
        state["reasons"][reason] = state["reasons"].get(reason, 0) + count
    now = time.monotonic()
    if state["at"] is not None and now - state["at"] < REFUSAL_WARNING_INTERVAL:
        return
    logger.warning(
        "alerts: the alert store refused %d event(s) by id since the last warning "
        "(%s); dropped them, kept the rest",
        state["count"],
        ", ".join(f"{r}: {n}" for r, n in sorted(state["reasons"].items())),
    )
    state.update(at=now, count=0, reasons={})


def _maybe_digest_refused() -> None:
    """Send the events dropped on a refusal to the NOTIFY seam.

    A drop is final, so it is loud even while the owner is up: the first one
    at once, later ones at most once per ``FALLBACK_AFTER_MINUTES`` with the
    count carried.
    """
    from .conf import alerts_settings
    from .fallback import notify

    if not buffer.refused_pending:
        return
    now = time.monotonic()
    every = float(alerts_settings.FALLBACK_AFTER_MINUTES) * 60
    if buffer.last_refused_digest and now - buffer.last_refused_digest < every:
        return
    service = alerts_settings.SERVICE or "a service"
    reasons = ", ".join(f"{r}: {n}" for r, n in sorted(buffer.refused_reasons.items()))
    subject = (
        f"alerts: {service}: the alert store refused {buffer.refused_pending} event(s) "
        f"for good ({reasons}); they were dropped"
    )
    notify(subject, "\n".join([subject, ""] + [_digest_line(e) for e in buffer.refused_recent]))
    buffer.last_refused_digest = now
    buffer.refused_pending = 0
    buffer.refused_reasons = {}
    buffer.refused_recent.clear()


def _maybe_digest_parked() -> None:
    """Name parked events in a digest to the NOTIFY seam, each in one: the
    first at once, later ones at most once per ``FALLBACK_AFTER_MINUTES``
    with the count carried. Lists the last ten, counts all; cleared only
    once the channel took it."""
    from .conf import alerts_settings
    from .fallback import notify

    if not buffer.parked_pending:
        return
    now = time.monotonic()
    every = float(alerts_settings.FALLBACK_AFTER_MINUTES) * 60
    if buffer.last_parked_digest and now - buffer.last_parked_digest < every:
        return
    service = alerts_settings.SERVICE or "a service"
    reasons = ", ".join(f"{r}: {n}" for r, n in sorted(buffer.parked_reasons.items()))
    subject = (
        f"alerts: {service}: parked {buffer.parked_pending} event(s) the alert store "
        f"kept refusing while it stored others ({reasons}); they are not sent again"
    )
    lines = [f"({reason}) {_digest_line(event)}" for reason, event in buffer.parked_recent]
    unlisted = buffer.parked_pending - len(lines)
    if unlisted > 0:
        lines.append(f"... and {unlisted} more")
    if not notify(subject, "\n".join([subject, ""] + lines)):
        # Kept, with the count, for the next attempt.
        return
    buffer.last_parked_digest = now
    buffer.parked_pending = 0
    buffer.parked_reasons = {}
    buffer.parked_recent.clear()


def _digest_line(item: dict) -> str:
    return f"[{item.get('level')}] {item.get('service')}: {(item.get('message') or '')[:200]}"


def hold(payloads: list[dict]) -> None:
    """Keep *payloads* in the outage buffer without an attempt (a backoff
    window is open)."""
    from .conf import alerts_settings

    with _report_lock:
        _hold(payloads, int(alerts_settings.BUFFER_MAX))


def _hold(payloads: list[dict], maximum: int) -> None:
    from ._delivery import record_dropped

    dropped = 0
    for item in payloads:
        dropped += buffer.push(item, maximum)
    record_dropped("buffer_full", dropped)


#: How deep json_safe walks before a value becomes a marker.
JSON_SAFE_MAX_DEPTH = 32
#: How many values (containers and leaves) one copy holds; past it, the rest
#: of each container is one ``"<truncated>"`` entry.
JSON_SAFE_MAX_NODES = 2000
#: The longest string value kept; longer ends in ``"<truncated>"``. The store
#: keeps ``services.MAX_CONTEXT_VALUE`` (2000) of it anyway. A longer KEY is
#: not cut: its entry is dropped for one ``"<truncated>"``.
JSON_SAFE_MAX_STRING = 2000
#: The total characters of keys and strings one copy holds.
JSON_SAFE_MAX_CHARS = 256_000

TRUNCATED = "<truncated>"

#: Characters no receiver and no store accepts in text: NUL (DRF's CharField,
#: PostgreSQL text and jsonb) and lone surrogates (DRF's CharField, UTF-8).
_UNSAFE_TEXT = re.compile("[\x00\ud800-\udfff]")
_REPLACEMENT = "\ufffd"


def clean_text(text) -> str:
    """*text* as a plain ``str`` with NULs and lone surrogates replaced."""
    text = str.__str__(text) if isinstance(text, str) else str(text)
    return _UNSAFE_TEXT.sub(_REPLACEMENT, text)


#: Ints wider than this many bits travel as text: CPython refuses to turn an
#: int of more than 4300 digits into a string, so ``json.dumps`` would raise
#: and the batch would be held for ever.
MAX_INT_BITS = 4096


def bounded_int(number: int):
    """*number* as a plain int, or ``"<int of N bits>"`` when it is too wide."""
    if isinstance(number, bool):
        return number
    bits = number.bit_length()
    return int(number) if bits <= MAX_INT_BITS else f"<int of {bits} bits>"


def finite(number: float):
    """A float JSON can carry: a non-finite one as ``"NaN"`` / ``"Infinity"``
    / ``"-Infinity"`` (strict JSON has no literal for them)."""
    number = float(number)
    if math.isfinite(number):
        return number
    if math.isnan(number):
        return "NaN"
    return "Infinity" if number > 0 else "-Infinity"


def json_safe(value, *, max_chars: int | None = None):
    """A JSON-encodable, bounded deep copy of *value*, walked, never flattened.

    Walked (keys kept): every ``collections.abc.Mapping`` (dict, mapping
    proxies, request headers, ChainMap, environ-like objects), dataclass
    instances, namedtuples and pydantic-shaped models (their fields as keys);
    lists, tuples, sets and frozensets become lists. Keys become plain
    ``str`` (see ``_key``). A container already on the current path is
    ``"<cycle>"``, one past ``JSON_SAFE_MAX_DEPTH`` is ``"<deep>"``.

    Leaves: str/int/float/bool/None as they are; uuid, Decimal, date/time,
    Path, bytes and classes as a bounded text; any OTHER object as its type
    name only (``"<Foo>"``), because its ``repr`` can carry a secret no key
    name points at. Iterators and generators are leaves and are not consumed.

    Bounded by ``JSON_SAFE_MAX_NODES`` / ``_STRING`` / ``_CHARS`` (or
    *max_chars*, when smaller) with a visible ``"<truncated>"``. Keys
    survive, which is what lets the store redact by key name. Never raises.
    """
    return _Walker(max_chars).walk(value, 0)


class _Walker:
    def __init__(self, max_chars: int | None = None) -> None:
        self.nodes = 0
        self.chars = 0
        self.max_chars = JSON_SAFE_MAX_CHARS if max_chars is None else min(max_chars, JSON_SAFE_MAX_CHARS)
        self.path: set[int] = set()

    def _text(self, text: str) -> str:
        text = clean_text(text)
        room = max(0, min(JSON_SAFE_MAX_STRING, self.max_chars - self.chars))
        if len(text) > room:
            text = text[:room] + TRUNCATED
        self.chars += len(text)
        return text

    def walk(self, value, depth: int):
        self.nodes += 1
        if isinstance(value, float):
            return finite(value)
        if isinstance(value, int):
            return bounded_int(value)
        if value is None:
            return value
        if isinstance(value, str):
            return self._text(value)
        items = _fields(value)
        if items is None and not isinstance(value, (list, tuple, set, frozenset)):
            return self._text(_leaf(value))
        marker = id(value)
        if marker in self.path:
            return "<cycle>"
        if depth >= JSON_SAFE_MAX_DEPTH:
            return "<deep>"
        self.path.add(marker)
        try:
            if items is not None:
                return self._mapping(items, depth)
            return self._sequence(value, depth)
        finally:
            self.path.discard(marker)

    def _room(self) -> int:
        return max(0, JSON_SAFE_MAX_NODES - self.nodes)

    def _mapping(self, items, depth: int) -> dict:
        try:
            pairs = list(_islice(items, self._room() + 1))
        except Exception:
            return {TRUNCATED: "<unreadable>"}
        out = {}
        for k, v in pairs:
            key = clean_text(_key(k))
            if self._room() <= 0 or self.chars + len(key) >= self.max_chars:
                self._mark(out)
                break
            if len(key) > JSON_SAFE_MAX_STRING:
                # A cut key could lose the segment redaction matches on: the
                # value is dropped rather than kept under a shortened name.
                self._mark(out)
                continue
            self.chars += len(key)
            out[key] = self.walk(v, depth + 1)
        return out

    def _mark(self, out: dict) -> None:
        if TRUNCATED not in out:
            self.nodes += 1
            out[TRUNCATED] = TRUNCATED

    def _sequence(self, value, depth: int) -> list:
        try:
            values = list(_islice(value, self._room() + 1))
        except Exception:
            return [TRUNCATED]
        out = []
        for v in values:
            if self._room() <= 0 or self.chars >= self.max_chars:
                self.nodes += 1
                out.append(TRUNCATED)
                break
            out.append(self.walk(v, depth + 1))
        return out


def _islice(iterable, n: int):
    from itertools import islice

    return islice(iterable, n)


def _fields(value):
    """``(key, value)`` pairs of a keyed container, or None for anything else."""
    from collections.abc import Mapping

    try:
        if isinstance(value, Mapping):
            return value.items()
        if isinstance(value, tuple) and isinstance(getattr(type(value), "_fields", None), tuple):
            return zip(type(value)._fields, value)
        if isinstance(value, type):
            return None
        import dataclasses

        if dataclasses.is_dataclass(value):
            return ((f.name, getattr(value, f.name, None)) for f in dataclasses.fields(value))
        declared = getattr(type(value), "model_fields", None) or getattr(type(value), "__fields__", None)
        if isinstance(declared, Mapping):
            return ((name, getattr(value, name, None)) for name in list(declared))
    except Exception:
        return None
    return None


def _key(key) -> str:
    """A key as a plain ``str``, spelled the way a human reads it.

    A str subclass is its own characters (not its ``__str__``). An Enum is its
    value when that is a string equal to its name (``"password"``), otherwise
    ``"Cls.NAME=value"`` for a string value and ``"Cls.NAME"`` for any other,
    so the store's redaction sees both the name and the value as segments.
    Anything else is ``str(key)``.
    """
    import enum

    try:
        if isinstance(key, enum.Enum):
            label = f"{type(key).__name__}.{key.name}"
            if isinstance(key.value, str):
                value = str.__str__(key.value)
                return value if value.lower() == str(key.name).lower() else f"{label}={value}"
            return label
        if isinstance(key, str):
            return str.__str__(key)
        return str(key)
    except Exception:
        return f"<{type(key).__name__}>"


def _leaf(value) -> str:
    import datetime
    import decimal
    import enum
    import ipaddress
    import pathlib
    import uuid

    try:
        from django.utils.functional import Promise
    except Exception:  # pragma: no cover - Django is a dependency
        Promise = ()
    try:
        if Promise and isinstance(value, Promise):
            return str(value)
        if isinstance(value, (ipaddress._BaseAddress, ipaddress._BaseNetwork)):
            return str(value)
        if isinstance(value, enum.Enum):
            return f"{type(value).__name__}.{value.name}"
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, (uuid.UUID, decimal.Decimal, datetime.timedelta, pathlib.PurePath)):
            return str(value)
        if isinstance(value, (bytes, bytearray)):
            return repr(bytes(value[:JSON_SAFE_MAX_STRING]))
        if isinstance(value, (complex, range)):
            return repr(value)
        if isinstance(value, type):
            return type.__repr__(value)
    except Exception:
        pass
    return f"<{type(value).__name__}>"


def _encode(batch: list[dict]) -> bytes:
    """The ``POST /report`` body. Strict JSON (``allow_nan=False``): the
    receiver's parser refuses ``NaN``/``Infinity`` for the whole batch."""
    try:
        return json.dumps({"events": batch}, allow_nan=False).encode("utf-8")
    except Exception:
        # One event json cannot encode must not cost the others drained with
        # it: sanitise per event and send them all. Per field, so the copy's
        # budget never cuts a trace or a message.
        return json.dumps(
            {"events": [_safe_event(event) for event in batch]}, allow_nan=False
        ).encode("utf-8")


def _safe_event(event) -> dict:
    if not isinstance(event, dict):
        return json_safe(event)
    return {clean_text(_key(k)): _safe_field(v) for k, v in event.items()}


def _safe_field(value):
    if isinstance(value, float):
        return finite(value)
    if isinstance(value, int):
        return bounded_int(value)
    if value is None:
        return value
    if isinstance(value, str):
        return clean_text(value)
    return json_safe(value)


#: ``ReportEventSerializer`` fields that are text, and the ones of them that
#: may not be blank (with the default the store would use).
_TEXT_FIELDS = (
    "message", "trace", "service", "release", "request_path", "trace_id", "exc_class",
)
_VOCABULARY_DEFAULTS = {"level": "error", "kind": "manual", "environment": "production"}


def _issue():
    from .models import Issue

    return Issue


def _event_model():
    from .models import ErrorEvent

    return ErrorEvent


#: Wire field -> (model, column) whose ``max_length`` bounds it.
_COLUMNS = {
    "service": (_issue, "service"),
    "exc_class": (_issue, "exception_class"),
    "environment": (_issue, "environment"),
    "level": (_issue, "level"),
    "kind": (_issue, "kind"),
    "release": (_event_model, "release"),
    "request_path": (_event_model, "request_path"),
    "trace_id": (_event_model, "trace_id"),
}


def wire_event(payload: dict) -> dict:
    """*payload* made acceptable to the receiver's ``ReportEventSerializer``
    and to the store, field by field — so a locally produced event can never
    be the one that gets a batch refused.

    Text fields: plain ``str``, NULs and lone surrogates replaced, cut to
    the store's own bound for the column (``_bound_text``: what the store
    would keep anyway, so nothing stored changes, and no single event can
    outgrow ``MIN_BATCH_BYTES`` after ``fit_event``); a number or a
    bool is its text, any other value (a dict, a list) its type name
    (``"<dict>"``), never its ``repr`` — a repr carries what redaction, which
    reads keys only in ``context``, cannot see. ``level`` /
    ``kind`` / ``environment``: non-blank, else the store's default.
    ``user_id`` and ``event_id``: a uuid string or None (a host whose user
    ids are integers has no uuid to link; an event without an id is stored
    without the duplicate check, as before). ``occurrences``: an int in
    ``[1, services.MAX_OCCURRENCES]``. ``context`` is the
    caller's: ``capture()`` hands it over already walked by ``json_safe``
    (finite numbers, clean text, bounded); a context handed over raw has its
    keys and strings cleaned too.
    """
    import uuid

    event = dict(payload)
    for name in _TEXT_FIELDS:
        if name in event:
            event[name] = _as_text(event[name])
    for name, default in _VOCABULARY_DEFAULTS.items():
        value = _as_text(event.get(name) or "")
        event[name] = value if value.strip() else default
    _bound_text(event)
    if isinstance(event.get("context"), (dict, list)):
        event["context"] = _clean_tree(event["context"])
    for name in ("user_id", "event_id"):
        value = event.get(name)
        if value is not None:
            try:
                if not isinstance(value, uuid.UUID):
                    value = uuid.UUID(str.__str__(value)) if isinstance(value, str) else None
                event[name] = str(value) if value is not None else None
            except (ValueError, TypeError, AttributeError):
                event[name] = None
    from .services import clamp_occurrences

    event["occurrences"] = clamp_occurrences(event.get("occurrences", 1) or 1)
    return event


def _clean_tree(value):
    """*value* with ``clean_text`` applied to every key and string of its
    dicts and lists, at any depth; anything else as it is."""
    if isinstance(value, dict):
        return {clean_text(k) if isinstance(k, str) else k: _clean_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean_tree(v) for v in value]
    if isinstance(value, str):
        return clean_text(value)
    return value


def _bound_text(event: dict) -> None:
    """Cut each text field the way the store cuts it (``services.record``):
    trace and message to ``MAX_TRACE``, every column-backed field with
    ``bounds.fit`` against that column. Idempotent, so the store's own cut
    of a capped value is a no-op and the row is what it always was."""
    from . import bounds
    from .services import MAX_TRACE

    for name in ("trace", "message"):
        if isinstance(event.get(name), str):
            event[name] = event[name][:MAX_TRACE]
    for name, (model, column) in _COLUMNS.items():
        if isinstance(event.get(name), str):
            event[name] = bounds.fit(model(), column, event[name])


def _as_text(value) -> str:
    """A wire text field: str, number or bool as text; None as ""; anything
    else as its type name."""
    if value is None:
        return ""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return clean_text(str(bounded_int(value)))
    if isinstance(value, float):
        return str(finite(value))
    return f"<{type(value).__name__}>"


def _post(batch: list[dict]) -> "_Answer | bool":
    """POST the batch to the owner, once. Never raises, never sleeps.

    The receiver's answer on a 202 or a readable 207 (``_read_answer``),
    False on anything else (``True`` from a replacement means delivered,
    nothing named). On a failure, records how the owner answered
    (``buffer.last_status``: the HTTP status, or None when nothing answered)
    for the fallback digest.
    """
    from .conf import alerts_settings

    url = (alerts_settings.OWNER_URL or "").rstrip("/") + REPORT_PATH
    key = alerts_settings.SERVICE_KEY or ""
    if not alerts_settings.OWNER_URL or not key:
        # A reporter with no address or no key is a misconfiguration the
        # system check reports at boot; here it is simply "cannot deliver",
        # which is what sends the payload to the buffer and then to Telegram.
        return False

    buffer.last_status = None
    try:
        request = urllib.request.Request(
            url,
            data=_encode(batch),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                SERVICE_KEY_HEADER: key,
            },
        )
        timeout = float(alerts_settings.TIMEOUT_SECONDS)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = response.status
            answer = _read_answer(status, response) if 200 <= status < 300 else None
            if answer is not None:
                return answer
            buffer.last_status = status
            logger.warning("alerts: owner answered %s; the chunk is held", status)
    except urllib.error.HTTPError as exc:
        buffer.last_status = exc.code
        # A refusal will not become right by being repeated: the batch waits
        # in the buffer on the backoff schedule and reaches the fallback,
        # which makes the misconfiguration visible instead of a retry storm.
        if 400 <= exc.code < 500:
            logger.warning("alerts: owner refused the report (%s)", exc.code)
        else:
            logger.warning("alerts: owner error %s", exc.code)
    except Exception as exc:
        logger.warning("alerts: owner unreachable (%s)", exc)
    return False


def _schedule_retry() -> None:
    """After a failure: no attempt before the next step of RETRY_BACKOFF.

    The last step repeats for as long as the outage lasts. An empty schedule
    means no timer: the held events go up with the next event or flush.
    """
    from ._delivery import _clock
    from .conf import alerts_settings

    backoff = [float(step) for step in (alerts_settings.RETRY_BACKOFF or [])]
    buffer.failures += 1
    if not backoff:
        buffer.next_attempt_at = 0.0
        return
    step = backoff[min(buffer.failures - 1, len(backoff) - 1)]
    buffer.next_attempt_at = _clock() + step


def retry_timer_armed() -> bool:
    """Whether held events are due for a retry on the clock alone."""
    from .conf import alerts_settings

    return bool(alerts_settings.RETRY_BACKOFF) and buffer.failures > 0


def _mark_up() -> None:
    buffer.down_since = None
    buffer.last_fallback = 0.0
    buffer.failures = 0
    buffer.next_attempt_at = 0.0
    buffer.last_status = None
    buffer.last_cause = None


def _mark_down() -> None:
    if buffer.down_since is None:
        buffer.down_since = time.monotonic()


def _maybe_fallback() -> None:
    """Digest the buffer to the NOTIFY seam once the owner has been down long enough.

    Not on the first failure: a restart or a deploy is a few seconds of
    unreachable owner, and a channel that shouts through every deploy is a
    channel people mute. ``FALLBACK_AFTER_MINUTES`` is how long silence is
    allowed to be normal.
    """
    from .conf import alerts_settings
    from .fallback import notify

    if buffer.down_since is None:
        return
    after = float(alerts_settings.FALLBACK_AFTER_MINUTES) * 60
    now = time.monotonic()
    if now - buffer.down_since < after:
        return
    if buffer.last_fallback and now - buffer.last_fallback < after:
        return

    items = buffer.peek()
    if not items:
        return
    buffer.last_fallback = now
    service = alerts_settings.SERVICE or "a service"
    status = buffer.last_status
    if buffer.last_cause:
        cause = buffer.last_cause
    elif status is None:
        cause = "cannot reach the alert store"
    elif status < 300:
        cause = f"the alert store's answer cannot be read (HTTP {status})"
    elif status < 500:
        # The store WAS reached: a broken ALLOWED_HOSTS, a key, a proxy.
        cause = f"the alert store refuses the batch (HTTP {status})"
    else:
        cause = f"the alert store fails (HTTP {status})"
    subject = (
        f"alerts: {service}: {cause} ({len(items)} event(s) buffered"
        + (f", {buffer.dropped} dropped" if buffer.dropped else "")
        + ")"
    )
    notify(subject, "\n".join([subject, ""] + [_digest_line(item) for item in items[-10:]]))


def reset() -> None:
    """Stop the delivery worker, forget the queue, the buffer and the outage
    clock. For tests and worker reload."""
    from ._delivery import stop

    stop()
    buffer.reset()
    _refusal_warning.update(at=None, count=0, reasons={})


def _after_fork_in_child() -> None:
    global _report_lock
    _report_lock = threading.Lock()
    buffer.after_fork()
    _refusal_warning.update(at=None, count=0, reasons={})


__all__ = [
    "send",
    "deliver",
    "resolve_mode",
    "buffer",
    "reset",
    "REPORT_PATH",
    "SERVICE_KEY_HEADER",
]

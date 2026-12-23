"""``DELIVERY="sync"`` in owner mode, inside callers' transactions.

A capture inside a caller's open transaction stores its own event there and
attempts nothing else; until that transaction commits the event is in
flight, and no other thread and no worker attempts it. No lock of this
library is held across a store, and every store waits at most
``STORE_LOCK_TIMEOUT_MS`` for a row lock (PostgreSQL), so two requests never
wait on each other for longer than that, and never deadlock.

The threaded tests are bounded three ways, so a regression fails instead of
hanging: every thread is joined with a timeout, every test connection has a
``statement_timeout``, and a watchdog ends the process.
"""
import faulthandler
import threading
import time
import uuid

import pytest
from django.db import connection, connections, transaction

import stapel_alerts
from stapel_alerts import services, transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent, ReceivedEvent

from .intake_harness import stored_messages

pytestmark = pytest.mark.django_db(transaction=True)

#: Seconds a threaded test may take before the watchdog ends the run.
WATCHDOG_SECONDS = 120
#: The longest a step that must not wait for another transaction may take.
NO_WAIT = 1.0
#: A step allowed to wait out one row lock.
ONE_LOCK = getattr(transport, "STORE_LOCK_TIMEOUT_MS", 500) / 1000 + NO_WAIT


def _owner(settings, **extra):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-owner", "RATE_LIMIT": 10**6, "NOTIFY": "none", "RETRY_BACKOFF": [],
        "DELIVERY": "sync", "EVENTS_PER_ISSUE": 10**6, **extra,
    }


def _payload(message):
    return transport.wire_event({"event_id": str(uuid.uuid4()), "message": message})


def _counts():
    from collections import Counter

    return Counter(stored_messages())


@pytest.fixture
def watchdog():
    """Ends the run if the test hangs; the test's own connection gives up on
    a statement, so the teardown's truncate cannot wait for ever either."""
    faulthandler.dump_traceback_later(WATCHDOG_SECONDS, exit=True)
    _bound_statements()
    yield
    faulthandler.cancel_dump_traceback_later()


def _bound_statements():
    """This thread's connection gives up on any statement after 15 s."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SET statement_timeout = '15s'")


class _Run:
    """A thread with a bounded connection; its errors are kept, not lost."""

    def __init__(self, target, name):
        self.error = None
        self.thread = threading.Thread(target=self._run, args=(target,), name=name, daemon=True)

    def _run(self, target):
        try:
            _bound_statements()
            target()
        except BaseException as exc:  # pragma: no cover - reported by join()
            self.error = exc
        finally:
            connections.close_all()

    def start(self):
        self.thread.start()
        return self

    def join(self, timeout=20):
        self.thread.join(timeout)
        assert not self.thread.is_alive(), f"{self.thread.name} did not finish in {timeout} s"
        if self.error is not None:
            raise self.error


# ── No lock is held across a store ─────────────────────────────────────


@pytest.mark.parametrize("inside", [True, False], ids=["in-a-transaction", "autocommit"])
def test_a_store_in_progress_never_makes_another_capture_wait(settings, monkeypatch, watchdog, inside):
    """One thread's store is slow (a lock, a slow disk); another thread's
    capture meanwhile does not wait for it."""
    _owner(settings)
    real = transport._record_bounded
    entered, gate = threading.Event(), threading.Event()

    def _slow(payload, source):
        if payload.get("message") == "slow":
            entered.set()
            gate.wait(10)
        return real(payload, source)

    monkeypatch.setattr(transport, "_record_bounded", _slow)

    def _slow_capture():
        if inside:
            with transaction.atomic():
                capture("slow")
        else:
            capture("slow")

    slow = _Run(_slow_capture, "slow").start()
    try:
        assert entered.wait(5)
        fast = _Run(lambda: capture("fast"), "fast").start()
        fast.thread.join(3)
        finished = not fast.thread.is_alive()
    finally:
        gate.set()
    slow.join()
    fast.join()
    assert finished, "a capture waited for another thread's store"
    assert sorted(stored_messages()) == ["fast", "slow"]


# ── Two transactions capturing at once ─────────────────────────────────


@pytest.mark.postgres
@pytest.mark.parametrize("same_issue", [True, False], ids=["same-issue", "different-issues"])
def test_two_transactions_capturing_at_once_both_finish(settings, watchdog, same_issue):
    """A captures in its transaction, B captures in its own, A captures
    again. Both finish within one lock wait, and once both committed every
    event is stored exactly once."""
    _owner(settings)
    a_in, b_in = threading.Event(), threading.Event()
    took = {}

    def _a():
        with transaction.atomic():
            capture("shared" if same_issue else "A first")
            a_in.set()
            assert b_in.wait(5)
            time.sleep(0.2)
            started = time.monotonic()
            capture("A second")
            took["a"] = time.monotonic() - started

    def _b():
        assert a_in.wait(5)
        with transaction.atomic():
            b_in.set()
            started = time.monotonic()
            capture("shared" if same_issue else "B own")
            took["b"] = time.monotonic() - started

    started = time.monotonic()
    a, b = _Run(_a, "request-a").start(), _Run(_b, "request-b").start()
    a.join()
    b.join()
    assert time.monotonic() - started < 5
    assert took["a"] < ONE_LOCK and took["b"] < ONE_LOCK, took

    # Whatever waited out a lock is held, and goes with the next attempt.
    transport.deliver([], respect_backoff=False)
    expected = {"shared": 2, "A second": 1} if same_issue else {"A first": 1, "B own": 1, "A second": 1}
    assert dict(_counts()) == expected
    assert ReceivedEvent.objects.count() == sum(expected.values())
    assert len(transport.buffer) == 0


@pytest.mark.postgres
def test_an_autocommit_capture_does_not_wait_for_another_transaction(settings, watchdog):
    """B captures outside a transaction while A's is open for 3 s: B attempts
    the held events, never A's uncommitted one, and returns at once."""
    _owner(settings)
    transport.hold([_payload(f"held-{i}") for i in range(3)])
    a_in, done = threading.Event(), threading.Event()
    took = {}

    def _a():
        with transaction.atomic():
            capture("from A")
            a_in.set()
            done.wait(3)

    def _b():
        assert a_in.wait(5)
        started = time.monotonic()
        capture("from B")
        took["b"] = time.monotonic() - started
        done.set()

    a, b = _Run(_a, "request-a").start(), _Run(_b, "request-b").start()
    b.join()
    a.join()
    assert took["b"] < NO_WAIT, took
    assert dict(_counts()) == {"from A": 1, "from B": 1, "held-0": 1, "held-1": 1, "held-2": 1}
    assert len(transport.buffer) == 0


@pytest.mark.postgres
def test_a_lock_waited_out_inside_a_transaction_leaves_it_usable(settings, watchdog):
    """B's store meets A's uncommitted issue row: it gives up after the
    bound, the event is held, and B's own transaction goes on and commits."""
    from django.contrib.auth import get_user_model

    _owner(settings)
    a_in, b_done = threading.Event(), threading.Event()
    seen = {}

    def _a():
        with transaction.atomic():
            capture("one bug")
            a_in.set()
            assert b_done.wait(10)

    def _b():
        assert a_in.wait(5)
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SHOW lock_timeout")
                seen["before"] = cursor.fetchone()[0]
            started = time.monotonic()
            capture("one bug")
            seen["took"] = time.monotonic() - started
            with connection.cursor() as cursor:
                cursor.execute("SHOW lock_timeout")
                seen["after"] = cursor.fetchone()[0]
            get_user_model().objects.create_user(username="b-request", password="x")
        seen["held"] = [e["message"] for e in transport.buffer.peek() if e not in pending()]
        b_done.set()

    def pending():
        return [e for group in transport.buffer.pending for e in group.events]

    a, b = _Run(_a, "request-a").start(), _Run(_b, "request-b").start()
    b.join()
    a.join()
    assert seen["took"] < ONE_LOCK
    assert seen["before"] == seen["after"]
    assert get_user_model().objects.filter(username="b-request").exists()
    assert seen["held"] == ["one bug"]
    # A's commit gave the held event its attempt.
    assert dict(_counts()) == {"one bug": 2}
    assert len(transport.buffer) == 0


@pytest.mark.postgres
def test_a_capture_inside_a_transaction_leaves_its_lock_timeout_alone(settings):
    _owner(settings)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '7s'")
        capture("inside")
        with connection.cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            assert cursor.fetchone()[0] == "7s"
    assert stored_messages() == ["inside"]


# ── Rollback, thread death, stale marks ────────────────────────────────


def test_a_rolled_back_transaction_holds_its_events_and_they_are_stored_once(settings):
    _owner(settings)
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            capture("rb-1")
            capture("rb-2")
            # In flight: counted as held, not attempted by anyone else.
            assert len(transport.buffer) == 2 and transport.buffer.held_count() == 0
            raise RuntimeError("the view fails")
    assert ErrorEvent.objects.count() == 0
    assert sorted(e["message"] for e in transport.buffer.peek()) == ["rb-1", "rb-2"]

    capture("next")
    capture("next again")
    assert dict(_counts()) == {"rb-1": 1, "rb-2": 1, "next": 1, "next again": 1}
    assert len(transport.buffer) == 0


def test_a_capture_in_a_transaction_stores_only_its_own_event(settings, monkeypatch):
    """1000 captures in one transaction cost one store each: nothing held is
    re-attempted, nothing stored counts as dropped."""
    from stapel_core.observability import metrics

    _owner(settings, BUFFER_MAX=500)
    transport.hold([_payload(f"held-{i}") for i in range(3)])
    calls = []
    real = services.record
    monkeypatch.setattr(services, "record", lambda **kw: calls.append(kw["message"]) or real(**kw))
    dropped = []
    counter = metrics.counter

    def _counter(name, value=1.0, labels=None, **kw):
        if name == "alerts_dropped_total":
            dropped.append(((labels or {}).get("reason"), value))
        return counter(name, value, labels=labels, **kw)

    monkeypatch.setattr(metrics, "counter", _counter)
    started = time.monotonic()
    with transaction.atomic():
        for i in range(1000):
            capture(f"m{i}")
        assert calls == [f"m{i}" for i in range(1000)]
    took = time.monotonic() - started
    assert took < 120, took
    # The commit gives the held events their attempt, outside the transaction.
    assert sorted(calls[1000:]) == ["held-0", "held-1", "held-2"]
    assert dropped == []
    assert len(set(stored_messages())) == 1003 and ErrorEvent.objects.count() == 1003
    assert len(transport.buffer) == 0


def test_events_past_the_in_flight_bound_are_counted_when_the_transaction_rolls_back(
    settings, monkeypatch
):
    from stapel_core.observability import metrics

    _owner(settings, BUFFER_MAX=5)
    dropped = []
    counter = metrics.counter
    monkeypatch.setattr(
        metrics, "counter",
        lambda name, value=1.0, labels=None, **kw: (
            dropped.append(((labels or {}).get("reason"), value)) if name == "alerts_dropped_total" else None
        ) or counter(name, value, labels=labels, **kw),
    )
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            for i in range(8):
                capture(f"m{i}")
            raise RuntimeError
    transport.deliver([], respect_backoff=False)
    assert sorted(stored_messages()) == [f"m{i}" for i in range(5)]
    assert dropped == [("buffer_full", 3.0)]


def test_a_mark_of_a_dead_thread_or_past_the_stale_bound_is_held_again(settings, monkeypatch):
    """Bookkeeping alone: another thread's in-flight group is skipped while
    its thread lives and the bound holds, and held again otherwise."""
    _owner(settings)
    maximum = 100
    group = transport._Pending(connection, transport._Token())
    group.events.append(_payload("orphan"))
    other = threading.Thread(target=lambda: None)
    other.start()
    group.thread = threading.Thread(target=threading.Event().wait, args=(5,), daemon=True)
    group.thread.start()
    transport.buffer.pending.append(group)
    with transport._report_lock:
        transport._reclaim(maximum)
    assert transport.buffer.held_count() == 0 and len(transport.buffer) == 1

    monkeypatch.setattr(transport, "IN_FLIGHT_STALE_SECONDS", 0.0)
    time.sleep(0.01)
    with transport._report_lock:
        transport._reclaim(maximum)
    assert transport.buffer.held_count() == 1 and transport.buffer.pending == []

    transport.buffer.reset()
    monkeypatch.setattr(transport, "IN_FLIGHT_STALE_SECONDS", 300.0)
    other.join()
    group = transport._Pending(connection, transport._Token())
    group.events.append(_payload("orphan"))
    group.thread = other
    transport.buffer.pending.append(group)
    with transport._report_lock:
        transport._reclaim(maximum)
    assert transport.buffer.held_count() == 1 and transport.buffer.pending == []


@pytest.mark.postgres
def test_a_thread_that_died_inside_its_transaction_does_not_cost_its_events(settings, watchdog):
    """Its events are held again at once; a store of one waits out at most
    the lock bound while the dead transaction still holds the row, and is
    stored once the database ended that transaction."""
    _owner(settings)
    left = {}

    def _dies():
        transaction.atomic().__enter__()
        capture("orphan")
        left["connection"] = connection.connection

    thread = threading.Thread(target=_dies, name="dies")
    thread.start()
    thread.join(10)
    try:
        assert not thread.is_alive()
        assert len(transport.buffer) == 1 and transport.buffer.held_count() == 0

        started = time.monotonic()
        assert transport.deliver([], respect_backoff=False) is False
        assert time.monotonic() - started < ONE_LOCK
        assert [e["message"] for e in transport.buffer.peek()] == ["orphan"]
    finally:
        if "connection" in left:
            left["connection"].close()
    assert transport.deliver([], respect_backoff=False) is True
    assert stored_messages() == ["orphan"]


@pytest.mark.postgres
def test_an_expired_mark_whose_transaction_then_commits_is_stored_once(
    settings, monkeypatch, watchdog
):
    """A transaction outlives the stale bound: its event is held again and
    attempted, waits out the lock, and the commit then releases it. The
    ledger keeps one row whatever the order."""
    _owner(settings)
    monkeypatch.setattr(transport, "IN_FLIGHT_STALE_SECONDS", 0.0)
    calls = []
    real = services.record
    monkeypatch.setattr(services, "record", lambda **kw: calls.append(kw["message"]) or real(**kw))
    a_in, go = threading.Event(), threading.Event()

    def _a():
        with transaction.atomic():
            capture("long transaction")
            a_in.set()
            assert go.wait(10)

    a = _Run(_a, "request-a").start()
    assert a_in.wait(5)
    started = time.monotonic()
    assert transport.deliver([], respect_backoff=False) is False
    assert time.monotonic() - started < ONE_LOCK
    go.set()
    a.join()
    # The commit released it: not attempted again.
    assert len(transport.buffer) == 0
    assert calls == ["long transaction", "long transaction"]
    assert stored_messages() == ["long transaction"]
    assert ReceivedEvent.objects.count() == 1
    assert len(transport.buffer) == 0


def test_a_commit_attempts_nothing_its_own_transaction_stored(settings, monkeypatch):
    """Events stored at two savepoint depths of one transaction: the commit
    releases both and attempts only what was held before."""
    _owner(settings)
    transport.hold([_payload("held")])
    calls = []
    real = services.record
    monkeypatch.setattr(services, "record", lambda **kw: calls.append(kw["message"]) or real(**kw))
    with transaction.atomic():
        capture("outer")
        with transaction.atomic():
            capture("inner")
    assert sorted(calls) == ["held", "inner", "outer"]
    assert sorted(stored_messages()) == ["held", "inner", "outer"]
    assert len(transport.buffer) == 0


# ── The worker beside an open caller transaction ───────────────────────


@pytest.mark.postgres
def test_the_worker_never_waits_on_an_open_caller_transaction(settings, watchdog, monkeypatch):
    """A's transaction holds an issue row and an event in flight. A flush
    meanwhile skips A's event, waits out at most one lock for the held event
    of A's issue, stores the rest, and returns."""
    _owner(settings)
    attempted = []
    real = services.record
    monkeypatch.setattr(
        services, "record",
        lambda **kw: attempted.append((threading.current_thread().name, kw["message"])) or real(**kw),
    )
    a_in, go = threading.Event(), threading.Event()

    def _a():
        with transaction.atomic():
            capture("busy issue")
            a_in.set()
            assert go.wait(15)

    a = _Run(_a, "request-a").start()
    try:
        assert a_in.wait(5)
        settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "DELIVERY": "async"}
        transport.hold([_payload("busy issue")])
        started = time.monotonic()
        assert capture("quiet issue") is True
        stapel_alerts.flush(10)
        took = time.monotonic() - started
    finally:
        go.set()
        a.join()
    assert took < ONE_LOCK + NO_WAIT, took
    worker = [m for name, m in attempted if name == "stapel-alerts-delivery"]
    assert sorted(worker) == ["busy issue", "quiet issue"]
    assert stapel_alerts.flush(10) is True
    assert dict(_counts()) == {"busy issue": 2, "quiet issue": 1}


def test_the_worker_does_not_spin_on_events_it_may_not_attempt(settings, monkeypatch):
    """Only events in a caller's open transaction are left, and the retry
    timer is armed: the worker waits instead of attempting nothing in a loop."""
    from stapel_alerts import _delivery

    _owner(settings, DELIVERY="async", RETRY_BACKOFF=[0.01])
    group = transport._Pending(connection, transport._Token())
    group.events.append(_payload("in flight"))
    transport.buffer.pending.append(group)
    transport.buffer.failures = 1
    transport.buffer.next_attempt_at = 0.0
    calls = []
    real = transport.deliver
    monkeypatch.setattr(
        transport, "deliver", lambda *a, **kw: calls.append(1) or real(*a, **kw)
    )
    state = _delivery._get_state()
    with state.cv:
        assert _delivery._ensure_worker(state)
    time.sleep(0.5)
    assert len(calls) <= 1, f"{len(calls)} empty attempts"
    transport.buffer.pending.clear()

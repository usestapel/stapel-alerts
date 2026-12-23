"""Owner mode holds what its local store cannot write, at a bounded cost.

A monolith or an owner stores its own captures in process. When the
database is unreachable, one attempt costs one failed store, not one per
held event: the first failure that says the store itself is unreachable
holds the rest of the attempt, logs one line, and the next attempt waits for
the backoff. A failure of one event alone (its own data) does not stop the
others. ``flush()`` attempts every held event, even one inside its own step
of ``RETRY_BACKOFF``: it is the last chance at exit. And with
``DELIVERY="sync"`` a capture inside the caller's transaction never takes
held events down with that transaction's rollback.
"""
import logging
import uuid

import pytest
from django.db import InterfaceError, OperationalError, ProgrammingError, transaction

import stapel_alerts
from stapel_alerts import _delivery, services, transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent

from .intake_harness import stored_messages

pytestmark = pytest.mark.django_db(transaction=True)


def _owner(settings, **extra):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-owner", "RATE_LIMIT": 10**6, "NOTIFY": "none", **extra,
    }


def _payload(message):
    return transport.wire_event({"event_id": str(uuid.uuid4()), "message": message})


def _held():
    return [e["message"] for e in transport.buffer.peek()]


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(_delivery, "_clock", lambda: now["t"])
    return now


# ── M1: an unreachable store costs one store call per attempt ──────────


@pytest.mark.parametrize("error", [OperationalError, InterfaceError], ids=lambda e: e.__name__)
def test_an_unreachable_store_costs_one_call_per_attempt(settings, monkeypatch, caplog, error):
    _owner(settings, BUFFER_MAX=500, RETRY_BACKOFF=[1, 5, 30])
    calls = []

    def _down(**kwargs):
        calls.append(kwargs["message"])
        raise error("could not connect to server")

    monkeypatch.setattr(services, "record", _down)
    transport.hold([_payload(f"e{i}") for i in range(300)])
    with caplog.at_level(logging.WARNING, logger="stapel_alerts"):
        assert transport.deliver([_payload("new")], respect_backoff=False) is False

    assert calls == ["e0"]
    assert len(transport.buffer) == 301
    lines = [r for r in caplog.records if r.name.startswith("stapel_alerts")]
    assert len(lines) == 1, [r.getMessage() for r in lines]
    assert lines[0].exc_info is None
    assert "unreachable" in lines[0].getMessage() and "301" in lines[0].getMessage()
    # The owner is down: the next attempt waits for the schedule.
    assert transport.buffer.down_since is not None
    assert transport.buffer.failures == 1
    # No event counts an attempt toward parking: none was measured alone.
    assert transport.buffer.held == {}


def test_an_unreachable_store_after_some_stored_holds_the_rest_whole(settings, monkeypatch):
    _owner(settings, RETRY_BACKOFF=[1, 5, 30])
    real = services.record
    stored = []

    def _record(**kwargs):
        if len(stored) == 2:
            raise OperationalError("server closed the connection unexpectedly")
        stored.append(kwargs["message"])
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    events = [_payload(f"e{i}") for i in range(5)]
    assert transport.deliver(events, respect_backoff=False) is False
    assert sorted(stored_messages()) == ["e0", "e1"]
    assert _held() == ["e2", "e3", "e4"]
    assert transport.buffer.down_since is not None and transport.buffer.failures == 1
    assert transport.buffer.held == {}

    monkeypatch.setattr(services, "record", real)
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(stored_messages()) == [f"e{i}" for i in range(5)]


def test_a_failure_of_one_event_does_not_stop_the_others(settings, monkeypatch):
    _owner(settings, RETRY_BACKOFF=[])
    from django.db import DataError

    real = services.record

    def _record(**kwargs):
        if kwargs["message"].startswith("bad"):
            raise DataError("invalid input for this event")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    events = [_payload(m) for m in ("a", "bad-1", "b", "bad-2", "c")]
    assert transport.deliver(events, respect_backoff=False) is False
    assert sorted(stored_messages()) == ["a", "b", "c"]
    assert _held() == ["bad-1", "bad-2"]
    assert transport.buffer.down_since is None


def test_a_programming_error_of_one_event_does_not_hold_the_others(settings, monkeypatch):
    """A ProgrammingError of the event's own (a value the driver cannot
    adapt) is that event's failure; only a missing schema stops an attempt."""
    _owner(settings, RETRY_BACKOFF=[])
    real = services.record

    def _record(**kwargs):
        if kwargs["message"] == "poison":
            raise ProgrammingError("can't adapt type 'Thing'")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    transport.deliver([_payload("poison")], respect_backoff=False)
    for i in range(5):
        transport.deliver([_payload(f"g{i}")], respect_backoff=False)
    assert sorted(stored_messages()) == [f"g{i}" for i in range(5)]
    assert _held() == ["poison"]
    assert transport.buffer.down_since is None


class _State(Exception):
    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


def _caused(error, message, sqlstate=None):
    exc = error(message)
    if sqlstate:
        exc.__cause__ = _State(sqlstate)
    return exc


@pytest.mark.parametrize(
    "exc, unreachable",
    [
        (_caused(OperationalError, "could not connect to server"), True),
        (_caused(InterfaceError, "connection already closed"), True),
        (_caused(OperationalError, "no such table: stapel_alerts_receivedevent"), True),
        (_caused(OperationalError, "canceling statement due to lock timeout", "55P03"), False),
        (_caused(OperationalError, "deadlock detected", "40P01"), False),
        (_caused(ProgrammingError, 'relation "x" does not exist', "42P01"), True),
        (_caused(ProgrammingError, 'column "y" does not exist', "42703"), True),
        (_caused(ProgrammingError, "can't adapt type 'Thing'"), False),
        (_caused(ProgrammingError, "syntax error", "42601"), False),
        (_caused(ProgrammingError, "Cannot operate on a closed database."), True),
    ],
    ids=lambda v: v if isinstance(v, bool) else str(v)[:40],
)
def test_what_says_the_store_is_unreachable(exc, unreachable):
    assert transport._unreachable(exc) is unreachable


def test_a_sync_capture_inside_the_backoff_window_does_not_touch_the_store(
    settings, monkeypatch, clock
):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[30])
    calls = []

    def _down(**kwargs):
        calls.append(kwargs["message"])
        raise OperationalError("could not connect to server")

    monkeypatch.setattr(services, "record", _down)
    assert capture("first") is True
    assert calls == ["first"]
    clock["t"] += 10
    assert capture("second") is True
    assert calls == ["first"]
    assert _held() == ["first", "second"]
    clock["t"] += 30
    assert capture("third") is True
    assert calls == ["first", "first"]


# ── M3: flush() attempts every held event ──────────────────────────────


def _hold_one_alone(monkeypatch):
    """``flaky`` held alone beside a stored event, inside its own step; the
    switch makes the store take it."""
    real = services.record
    flaky = {"on": True}

    def _record(**kwargs):
        if flaky["on"] and kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    transport.deliver([_payload("before"), _payload("flaky")], respect_backoff=False)
    assert _held() == ["flaky"]
    assert transport.buffer.down_since is None
    return flaky


def test_flush_attempts_a_held_event_inside_its_own_step(settings, monkeypatch):
    """At exit an event with one transient store failure in the last 30 s
    was lost: flush() skipped it because its own step had not come."""
    _owner(settings, RETRY_BACKOFF=[30, 60])
    flaky = _hold_one_alone(monkeypatch)
    flaky["on"] = False
    assert capture("later") is True
    stapel_alerts.flush(3)
    assert sorted(stored_messages()) == ["before", "flaky", "later"]
    assert len(transport.buffer) == 0
    assert stapel_alerts.flush(3) is True


def test_the_exit_flush_attempts_a_held_event_inside_its_own_step(settings, monkeypatch):
    _owner(settings, RETRY_BACKOFF=[30, 60])
    flaky = _hold_one_alone(monkeypatch)
    flaky["on"] = False
    assert capture("later") is True
    assert _delivery.wait_idle(3) is True
    _delivery._flush_at_exit()
    assert sorted(stored_messages()) == ["before", "flaky", "later"]
    assert len(transport.buffer) == 0


def test_a_forced_attempt_does_not_count_toward_parking(settings, monkeypatch, clock):
    """Parking counts attempts spaced by the schedule; a flush between two
    steps is one more attempt, not one more step."""
    _owner(settings, RETRY_BACKOFF=[30, 60])
    real = services.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    flaky = _payload("flaky")
    transport.deliver([flaky, _payload("ok-0")], respect_backoff=False)
    state = list(transport.buffer.held[flaky["event_id"]])
    assert state[1] == 1
    for i in range(3):
        # Beside a stored event: an attempt that measures the event alone.
        transport.deliver([_payload(f"ok-{i + 1}")], respect_backoff=False, force=True)
    assert transport.buffer.held[flaky["event_id"]] == state
    assert _held() == ["flaky"]
    assert transport.buffer.down_since is None


def test_a_held_event_inside_its_step_is_kept_when_nothing_is_due(settings, monkeypatch, clock):
    _owner(settings, RETRY_BACKOFF=[30, 60])
    real = services.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    transport.deliver([_payload("flaky"), _payload("ok-0")], respect_backoff=False)
    assert _held() == ["flaky"]
    # An unforced attempt with nothing due keeps what waits for its step.
    assert transport.deliver([], respect_backoff=False) is False
    assert _held() == ["flaky"]
    clock["t"] += 31
    monkeypatch.setattr(services, "record", real)
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(stored_messages()) == ["flaky", "ok-0"]


# ── M5: DELIVERY="sync" inside the caller's transaction ────────────────


def test_a_rolled_back_request_keeps_the_held_events_and_its_own(settings):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[])
    transport.hold([_payload(f"held-{i}") for i in range(3)])
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            assert capture("in request") is True
            raise RuntimeError("the view fails, the request rolls back")
    assert ErrorEvent.objects.count() == 0
    assert sorted(_held()) == ["held-0", "held-1", "held-2", "in request"]

    # Stored by the next attempt outside a doomed transaction.
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(stored_messages()) == ["held-0", "held-1", "held-2", "in request"]


def test_a_committed_request_releases_what_it_stored(settings):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[])
    transport.hold([_payload(f"held-{i}") for i in range(3)])
    with transaction.atomic():
        assert capture("in request") is True
        # Written inside the caller's transaction: not released before it commits.
        assert len(transport.buffer) == 4
    assert len(transport.buffer) == 0
    assert sorted(stored_messages()) == ["held-0", "held-1", "held-2", "in request"]


def test_a_rolled_back_savepoint_keeps_what_it_stored(settings):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[])
    with transaction.atomic():
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                assert capture("in savepoint") is True
                raise RuntimeError("inner block fails")
        ErrorEvent.objects.count()
    assert stored_messages() == []
    assert _held() == ["in savepoint"]
    assert transport.deliver([], respect_backoff=False) is True
    assert stored_messages() == ["in savepoint"]


def test_a_later_capture_in_the_same_transaction_stores_what_a_savepoint_lost(settings):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[])
    with transaction.atomic():
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                assert capture("in savepoint") is True
                raise RuntimeError("inner block fails")
        assert capture("after savepoint") is True
    assert sorted(stored_messages()) == ["after savepoint", "in savepoint"]
    assert len(transport.buffer) == 0


def test_a_sync_capture_in_a_broken_transaction_only_holds(settings, monkeypatch):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[])
    calls = []
    real = services.record
    monkeypatch.setattr(services, "record", lambda **kw: calls.append(kw) or real(**kw))
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            transaction.set_rollback(True)
            assert capture("in a broken transaction") is True
            raise RuntimeError("rolls back")
    assert calls == []
    assert _held() == ["in a broken transaction"]
    # The host's transaction is broken, not the store.
    assert transport.buffer.down_since is None


def test_a_sync_capture_bounds_its_work(settings, monkeypatch):
    _owner(settings, DELIVERY="sync", RETRY_BACKOFF=[], BUFFER_MAX=500)
    calls = []
    real = services.record
    monkeypatch.setattr(services, "record", lambda **kw: calls.append(kw["message"]) or real(**kw))
    transport.hold([_payload(f"held-{i}") for i in range(300)])
    assert capture("new") is True
    assert len(calls) == transport.SYNC_MAX_EVENTS
    assert "new" in calls
    assert len(transport.buffer) == 301 - transport.SYNC_MAX_EVENTS
    # What was not attempted is no failure: the owner is not marked down.
    assert transport.buffer.down_since is None and transport.buffer.failures == 0
    assert transport.buffer.held == {}

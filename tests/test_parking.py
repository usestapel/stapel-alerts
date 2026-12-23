"""An event the owner keeps refusing one by one is parked, not held forever.

A host serializer that always rejects one event (``retry_events``, reason
``rejected``), or a proxy limit smaller than the event but larger than its
neighbours (a 413 on it alone), used to hold that event for the process's
life: the owner marked down, an outage digest every
``FALLBACK_AFTER_MINUTES``, ``flush()`` False, and ``BUFFER_MAX`` never
reached because everything else was delivered.

Now such an event does not mark the owner down while the same receiver stores
the events around it. It is parked once it has been kept in
``PARK_AFTER_ATTEMPTS`` such attempts AND ``PARK_AFTER_MINUTES`` have passed
since the first: counted, named once in a digest with its reason. An attempt
in which the receiver stored nothing is no measurement and never counts.
"""
import uuid

import pytest
from rest_framework import serializers

import stapel_alerts
from stapel_alerts import _delivery, transport, views
from stapel_alerts.serializers import MAX_BATCH, ReportEventSerializer, ReportSerializer

from .intake_harness import stored_messages, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


class _RejectsPoison(ReportEventSerializer):
    def validate_message(self, value):
        if value.startswith("poison"):
            raise serializers.ValidationError("not here")
        return value


class _RejectsPoisonReport(ReportSerializer):
    events = _RejectsPoison(many=True, max_length=MAX_BATCH)


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(_delivery, "_clock", lambda: now["t"])
    return now


@pytest.fixture
def digests(monkeypatch):
    from stapel_alerts import fallback

    sent = []
    real = fallback.notify

    def _notify(subject, body):
        if subject.startswith("alerts: "):
            sent.append((subject, body))
            return True
        return real(subject, body)

    monkeypatch.setattr(fallback, "notify", _notify)
    return sent


@pytest.fixture
def dropped(monkeypatch):
    from stapel_core.observability import metrics

    counted = []
    real = metrics.counter

    def _counter(name, value=1.0, labels=None, **kwargs):
        if name == "alerts_dropped_total":
            counted.append(((labels or {}).get("reason"), value))
        return real(name, value, labels=labels, **kwargs)

    monkeypatch.setattr(metrics, "counter", _counter)
    return counted


def _payload(message, **extra):
    return transport.wire_event({"event_id": str(uuid.uuid4()), "message": message, **extra})


def _bounds(settings, attempts=3, minutes=10, fallback=0):
    settings.STAPEL_ALERTS = {
        **settings.STAPEL_ALERTS,
        "PARK_AFTER_ATTEMPTS": attempts,
        "PARK_AFTER_MINUTES": minutes,
        "FALLBACK_AFTER_MINUTES": fallback,
    }


def _held():
    return [e["message"] for e in transport.buffer.peek()]


def test_a_rejected_event_beside_stored_ones_is_parked_after_both_bounds(
    wire, settings, monkeypatch, clock, digests, dropped
):
    _bounds(settings, attempts=3, minutes=10)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1"), _payload("good-0")], respect_backoff=False)
    for i in range(1, 5):
        assert _held() == ["poison-1"]
        # The owner is up: the receiver stores everything else.
        assert transport.buffer.down_since is None and transport.buffer.failures == 0
        clock["t"] += 60
        transport.deliver([_payload(f"good-{i}")], respect_backoff=False)
    # Four attempts, but only four minutes: not yet.
    assert _held() == ["poison-1"] and digests == [] and dropped == []
    clock["t"] += 10 * 60
    transport.deliver([_payload("good-5")], respect_backoff=False)
    assert _held() == []
    assert dropped == [("parked_rejected", 1.0)]
    assert len(digests) == 1, digests
    subject, body = digests[0]
    assert "parked 1 event(s)" in subject and "rejected: 1" in subject
    assert "(rejected)" in body and "poison-1" in body
    # Named once: later attempts send no second digest about it.
    clock["t"] += 3600
    transport.deliver([_payload("good-6")], respect_backoff=False)
    assert len(digests) == 1
    assert sorted(stored_messages()) == [f"good-{i}" for i in range(7)]


def test_many_attempts_in_a_short_time_do_not_park(wire, settings, monkeypatch, clock, dropped):
    _bounds(settings, attempts=3, minutes=10)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1")], respect_backoff=False)
    for i in range(50):
        transport.deliver([_payload(f"good-{i}")], respect_backoff=False)
    assert _held() == ["poison-1"] and dropped == []


def test_an_attempt_that_stores_nothing_is_no_measurement(
    wire, settings, monkeypatch, clock, digests, dropped
):
    """Alone, the rejected event proves nothing about the receiver: the owner
    is marked down as before, and the parking bounds do not move."""
    _bounds(settings, attempts=1, minutes=1)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    for _ in range(5):
        clock["t"] += 3600
        transport.deliver([_payload("poison-alone")] if not len(transport.buffer) else [], respect_backoff=False)
    assert _held() == ["poison-alone"]
    assert transport.buffer.down_since is not None
    assert transport.buffer.held == {}
    assert dropped == []
    assert digests and "rejected: 1" in digests[-1][0]


def test_zero_never_parks(wire, settings, monkeypatch, clock, dropped):
    _bounds(settings, attempts=0, minutes=0)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1")], respect_backoff=False)
    for i in range(30):
        clock["t"] += 3600
        transport.deliver([_payload(f"good-{i}")], respect_backoff=False)
    assert _held() == ["poison-1"] and dropped == []
    assert transport.buffer.down_since is None


def test_an_event_only_a_proxy_refuses_is_parked_with_its_reason(
    wire, settings, clock, digests, dropped
):
    from .test_batch_bytes import _proxy

    _bounds(settings, attempts=2, minutes=5)
    wire.plan = _proxy(20_000)
    big = _payload("big", context={f"k{i}": "y" * 1_900 for i in range(20)})
    transport.deliver([big, _payload("small-0")], respect_backoff=False)
    assert _held() == ["big"] and transport.buffer.down_since is None
    clock["t"] += 6 * 60
    transport.deliver([_payload("small-1")], respect_backoff=False)
    assert _held() == []
    assert dropped == [("parked_413", 1.0)]
    assert digests and "413: 1" in digests[-1][0]
    assert sorted(stored_messages()) == ["small-0", "small-1"]


def test_flush_says_false_while_held_and_true_once_parked(wire, settings, monkeypatch, clock):
    _bounds(settings, attempts=2, minutes=1)
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "SERVICE": "svc-billing"}
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    from stapel_alerts._capture import capture

    assert capture("poison-1") is True and capture("good-0") is True
    assert stapel_alerts.flush(3) is False
    clock["t"] += 120
    assert capture("good-1") is True
    stapel_alerts.flush(3)
    assert _held() == []
    assert stapel_alerts.flush(3) is True


def test_the_defaults_are_bounded():
    from stapel_alerts.conf import DEFAULTS

    assert DEFAULTS["PARK_AFTER_ATTEMPTS"] == 20 and DEFAULTS["PARK_AFTER_MINUTES"] == 1440


def test_one_slow_hour_does_not_park(wire, settings, monkeypatch, clock, dropped):
    _bounds(settings, attempts=5, minutes=10)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1"), _payload("good-0")], respect_backoff=False)
    clock["t"] += 3600
    transport.deliver([_payload("good-1")], respect_backoff=False)
    assert _held() == ["poison-1"] and dropped == []


def test_each_parked_event_is_named_in_one_digest(wire, settings, monkeypatch, clock, digests):
    _bounds(settings, attempts=1, minutes=1, fallback=0)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-first"), _payload("good-0")], respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-1")], respect_backoff=False)
    transport.deliver([_payload("poison-second"), _payload("good-2")], respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-3")], respect_backoff=False)
    transport.deliver([_payload("good-4")], respect_backoff=False)
    bodies = [body for _, body in digests]
    assert len(bodies) == 2, digests
    assert "poison-first" in bodies[0] and "poison-second" not in bodies[0]
    assert "poison-second" in bodies[1] and "poison-first" not in bodies[1]


def test_the_retry_state_holds_only_events_still_held(wire, settings, monkeypatch, clock):
    """Bounded by the buffer: an event delivered or evicted leaves no state."""
    _bounds(settings, attempts=100, minutes=100)
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BUFFER_MAX": 3}
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)

    def _state_is_bounded():
        live = {e["event_id"] for e in transport.buffer.peek()}
        assert set(transport.buffer.held) <= live and len(transport.buffer.held) <= 3

    transport.deliver([_payload("poison-0"), _payload("good-0")], respect_backoff=False)
    assert set(transport.buffer.held) == {e["event_id"] for e in transport.buffer.peek()}
    for i in range(1, 6):
        # Newer refused events evict the older ones from the buffer.
        transport.deliver([_payload(f"poison-{i}"), _payload(f"poison-{i}b"), _payload(f"good-{i}")],
                          respect_backoff=False)
        _state_is_bounded()
    # The host is fixed: everything held is delivered, nothing is left.
    monkeypatch.setattr(views.ReportView, "request_serializer_class", ReportSerializer)
    assert transport.deliver([_payload("good-x")], respect_backoff=False) is True
    assert transport.buffer.held == {}


def _backoff(settings, steps):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "RETRY_BACKOFF": steps}


def _carried(wire, since, message):
    import json

    return sum(
        1 for body in wire.bodies[since:] for e in json.loads(body)["events"] if e["message"] == message
    )


def test_a_burst_after_a_quiet_hour_is_one_attempt(wire, settings, monkeypatch, clock, dropped):
    """Attempts count only when spaced by RETRY_BACKOFF: nineteen captures in
    one instant send the held event once, so they are one attempt."""
    _bounds(settings, attempts=20, minutes=60)
    _backoff(settings, [1, 5, 30])
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison"), _payload("g")], respect_backoff=False)
    clock["t"] += 3601
    since = len(wire.bodies)
    for i in range(19):
        transport.deliver([_payload(f"g{i}")], respect_backoff=False)
    assert dropped == [] and _held() == ["poison"]
    assert _carried(wire, since, "poison") == 1
    assert len([m for m in stored_messages() if m.startswith("g")]) == 20


def test_held_events_go_again_on_the_retry_schedule_not_with_every_capture(
    wire, settings, monkeypatch, clock
):
    import json

    _bounds(settings, attempts=20, minutes=1440)
    _backoff(settings, [1, 5, 30])
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    poison = [_payload(f"poison-{i}") for i in range(150)]
    transport.deliver([_payload("g"), *poison], respect_backoff=False)
    since = len(wire.bodies)
    for i in range(20):
        transport.deliver([_payload(f"g{i}")], respect_backoff=False)
    bodies = wire.bodies[since:]
    # Healthy events are not delayed, and the held ones wait for their step.
    assert len(bodies) == 20
    assert sum(len(json.loads(b)["events"]) for b in bodies) == 20
    assert len([m for m in stored_messages() if m.startswith("g")]) == 21
    assert len(_held()) == 150 and transport.buffer.down_since is None

    clock["t"] += 1
    since = len(wire.bodies)
    transport.deliver([_payload("g-after")], respect_backoff=False)
    assert all(_carried(wire, since, f"poison-{i}") == 1 for i in range(150))
    # The next step is 5 s: one second later they wait again.
    clock["t"] += 1
    since = len(wire.bodies)
    transport.deliver([_payload("g-after-2")], respect_backoff=False)
    assert _carried(wire, since, "poison-0") == 0


def test_the_attempt_bound_needs_the_schedule_to_pass(wire, settings, monkeypatch, clock, dropped):
    """The 20th attempt on [1, 5, 30] comes 1 + 5 + 17 x 30 s after the first
    at the earliest, however often events are captured."""
    _bounds(settings, attempts=20, minutes=1)
    _backoff(settings, [1, 5, 30])
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison"), _payload("g")], respect_backoff=False)
    clock["t"] += 120
    for i in range(400):
        clock["t"] += 1
        transport.deliver([_payload(f"g{i}")], respect_backoff=False)
    assert dropped == [] and _held() == ["poison"]
    clock["t"] += 1 + 5 + 18 * 30
    for i in range(30):
        clock["t"] += 30
        transport.deliver([_payload(f"h{i}")], respect_backoff=False)
    assert dropped == [("parked_rejected", 1.0)]


def test_zero_minutes_never_parks(wire, settings, monkeypatch, clock, dropped):
    _bounds(settings, attempts=2, minutes=0)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1"), _payload("good")], respect_backoff=False)
    for i in range(10):
        clock["t"] += 3600
        transport.deliver([_payload(f"good-{i}")], respect_backoff=False)
    assert _held() == ["poison-1"] and dropped == []


def test_zero_attempts_never_parks(wire, settings, monkeypatch, clock, dropped):
    _bounds(settings, attempts=0, minutes=1)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1"), _payload("good")], respect_backoff=False)
    for i in range(10):
        clock["t"] += 3600
        transport.deliver([_payload(f"good-{i}")], respect_backoff=False)
    assert _held() == ["poison-1"] and dropped == []


def test_an_attempt_with_a_chunk_refused_whole_does_not_count(
    wire, settings, monkeypatch, clock, dropped
):
    _bounds(settings, attempts=2, minutes=1)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison"), _payload("good")], respect_backoff=False)
    clock["t"] += 120
    # The first chunk is stored around the poison; the second is refused whole.
    wire.plan = ["ok", 503]
    transport.deliver([_payload(f"good-{i}") for i in range(MAX_BATCH)], respect_backoff=False)
    assert dropped == [] and "poison" in _held()
    assert transport.buffer.down_since is not None


def test_the_parking_digest_is_kept_until_the_channel_takes_it(
    wire, settings, monkeypatch, clock
):
    from stapel_alerts import fallback

    answers = [False, True]
    sent = []

    real = fallback.notify

    def _notify(subject, body):
        if not subject.startswith("alerts: "):
            return real(subject, body)
        sent.append((subject, body))
        return answers.pop(0) if answers else True

    monkeypatch.setattr(fallback, "notify", _notify)
    _bounds(settings, attempts=1, minutes=1, fallback=0)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-1"), _payload("good-0")], respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-1")], respect_backoff=False)
    assert len(sent) == 1 and "poison-1" in sent[0][1]
    transport.deliver([_payload("good-2")], respect_backoff=False)
    assert len(sent) == 2 and "parked 1 event(s)" in sent[1][0] and "poison-1" in sent[1][1]
    transport.deliver([_payload("good-3")], respect_backoff=False)
    assert len(sent) == 2


def test_the_parking_digest_lists_ten_and_counts_all(wire, settings, monkeypatch, clock, digests):
    _bounds(settings, attempts=1, minutes=1, fallback=0)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([*(_payload(f"poison-{i}") for i in range(15)), _payload("good-0")],
                      respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-1")], respect_backoff=False)
    assert len(digests) == 1
    subject, body = digests[0]
    assert "parked 15 event(s)" in subject
    assert sum(1 for line in body.splitlines() if line.startswith("(rejected)")) == 10
    assert "and 5 more" in body


def test_an_event_waiting_for_its_step_stays_held_beside_a_new_refusal(
    wire, settings, monkeypatch, clock
):
    _bounds(settings, attempts=20, minutes=1440)
    _backoff(settings, [30])
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    transport.deliver([_payload("poison-a"), _payload("good-0")], respect_backoff=False)
    clock["t"] += 1
    # poison-a waits for its step while poison-b is refused beside good-1.
    transport.deliver([_payload("poison-b"), _payload("good-1")], respect_backoff=False)
    assert _held() == ["poison-a", "poison-b"]


def test_a_second_parking_digest_waits_for_the_interval(
    wire, settings, monkeypatch, clock, digests
):
    _bounds(settings, attempts=1, minutes=1, fallback=10)
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _RejectsPoisonReport)
    wall = {"t": 5000.0}
    monkeypatch.setattr(transport.time, "monotonic", lambda: wall["t"])
    transport.deliver([_payload("poison-first"), _payload("good-0")], respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-1")], respect_backoff=False)
    transport.deliver([_payload("poison-second"), _payload("good-2")], respect_backoff=False)
    clock["t"] += 120
    transport.deliver([_payload("good-3")], respect_backoff=False)
    assert len(digests) == 1 and "poison-first" in digests[0][1]
    wall["t"] += 10 * 60
    transport.deliver([_payload("good-4")], respect_backoff=False)
    assert len(digests) == 2 and "poison-second" in digests[1][1]

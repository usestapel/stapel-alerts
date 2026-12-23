"""The receiver names the events it will not store; the reporter drops exactly those.

``POST /report`` answers 202 when every event was disposed of, and 207 with
the same body when some carry an addressed outcome: ``refused_events``
(``{event_id, reason, fields}``, failing the library's own check — dropped by
the reporter, counted in ``alerts_dropped_total{reason="refused_<reason>"}``,
one throttled WARNING, the fallback digest) and ``retry_events`` (a store
failure, or what a host's serializer refuses — kept and sent again). See
``test_receiver_configuration`` for the rule that decides a drop.

No dropping without an addressed signal: a whole-request 4xx still holds the
batch, a 0.5.2 receiver (no list in its body) makes the reporter behave as
0.5.2, and an id-less event (a 0.5.2 reporter) keeps the whole-batch 400.
"""
import json
import logging
import uuid

import pytest
from rest_framework import serializers

import stapel_alerts
from stapel_alerts import transport, views
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent
from stapel_alerts.serializers import ReportEventSerializer, ReportSerializer

from .intake_harness import stored_messages, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _body(*events) -> bytes:
    return json.dumps({"events": list(events)}).encode()


def _event(message, *, with_id=True, **extra):
    event = {"message": message, **extra}
    if with_id:
        event["event_id"] = str(uuid.uuid4())
    return event


class _HostEvent(ReportEventSerializer):
    """A host's stricter event shape, mounted through the serializer seam."""

    def validate_message(self, value):
        if value.startswith("REFUSE"):
            raise serializers.ValidationError("not here")
        return value


class _HostReport(ReportSerializer):
    events = _HostEvent(many=True)


@pytest.fixture
def strict_host(monkeypatch):
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _HostReport)


@pytest.fixture
def dropped(monkeypatch):
    from stapel_core.observability import metrics

    counted = []
    real = metrics.counter

    def _counter(name, value=1.0, labels=None, **kwargs):
        if name == "alerts_dropped_total":
            counted.append((labels or {}).get("reason"))
        return real(name, value, labels=labels, **kwargs)

    monkeypatch.setattr(metrics, "counter", _counter)
    return counted


# ── the receiver ─────────────────────────────────────────────────────────


def test_an_invalid_event_with_an_id_is_refused_alone(wire):
    bad = _event("bad date", occurred_at="not-a-date")
    status, content = wire.post(_body(_event("good-1"), bad, _event("good-2")))
    assert status == 207, content
    answer = json.loads(content)
    assert answer["refused_events"] == [
        {"event_id": bad["event_id"], "reason": "invalid", "fields": ["occurred_at"]}
    ]
    assert (answer["accepted"], answer["refused"], answer["retry_events"]) == (2, 1, [])
    assert sorted(stored_messages()) == ["good-1", "good-2"]


def test_a_refused_event_beside_a_store_failure_is_named_not_a_422(wire, monkeypatch):
    """Nothing stored, but the answer names both: one refused for good, one
    to send again. A 422 would hold both and name neither."""
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    bad = _event("bad date", occurred_at="not-a-date")
    flaky = _event("flaky")
    status, content = wire.post(_body(bad, flaky))
    assert status == 207, content
    answer = json.loads(content)
    assert [e["event_id"] for e in answer["refused_events"]] == [bad["event_id"]]
    assert answer["retry_events"] == [{"event_id": flaky["event_id"], "reason": "store_failed"}]


def test_an_invalid_event_without_an_id_still_refuses_the_batch(wire):
    """An old reporter's batch: the 0.5.2 answer, nothing stored."""
    status, content = wire.post(
        _body(_event("good", with_id=False), _event("bad", with_id=False, occurred_at="x"))
    )
    assert status == 400
    assert ErrorEvent.objects.count() == 0


def test_a_store_failure_is_named_for_retry_not_refused(wire, monkeypatch):
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    flaky = _event("flaky")
    status, content = wire.post(_body(_event("fine"), flaky))
    assert status == 207
    answer = json.loads(content)
    assert answer["retry_events"] == [{"event_id": flaky["event_id"], "reason": "store_failed"}]
    assert answer["refused_events"] == []
    assert answer["unstorable"] == 1


def test_duplicates_and_a_store_failure_name_the_failure(wire, monkeypatch):
    """A re-delivery whose new event fails to store: the duplicates were
    disposed of, so the answer names the failure instead of refusing all."""
    seen = _event("seen")
    wire.post(_body(seen))
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    flaky = _event("flaky")
    status, content = wire.post(_body(seen, flaky))
    assert status == 207, content
    answer = json.loads(content)
    assert answer["duplicates"] == 1
    assert [e["event_id"] for e in answer["retry_events"]] == [flaky["event_id"]]


def test_nothing_storable_is_still_a_422(wire, monkeypatch):
    """A store that cannot write at all (the database is down) refuses the
    request: the reporter holds the batch, as in 0.5.2."""
    def _record(**kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(views, "record", _record)
    status, _ = wire.post(_body(_event("a"), _event("b")))
    assert status == 422


# ── the reporter against the real receiver ───────────────────────────────


def test_the_reporter_drops_exactly_the_refused_and_keeps_the_rest(wire, dropped, caplog):
    """Refused for good = the library's own check (an ``occurred_at`` that is
    not ISO 8601), beside events the same answer stored."""
    def _payload(message, occurred_at=None):
        payload = {"event_id": str(uuid.uuid4()), "message": message}
        if occurred_at:
            payload["occurred_at"] = occurred_at
        return transport.wire_event(payload)

    with caplog.at_level(logging.WARNING, logger="stapel_alerts"):
        first = [_payload("one"), _payload("bad-a", "x"), _payload("two"), _payload("bad-b", "y")]
        assert transport.deliver(first, respect_backoff=False) is True
        assert transport.deliver([_payload("three"), _payload("bad-c", "z")], respect_backoff=False)

    assert sorted(stored_messages()) == ["one", "three", "two"]
    assert len(transport.buffer) == 0
    assert dropped == ["refused_invalid", "refused_invalid"]
    assert transport.buffer.dropped == 3
    warnings = [r for r in caplog.records if "refused" in r.getMessage() and "by id" in r.getMessage()]
    assert len(warnings) == 1, [r.getMessage() for r in warnings]
    assert "invalid: 2" in warnings[0].getMessage()


def test_what_a_host_serializer_refuses_is_kept_not_dropped(wire, strict_host, dropped):
    for message in ("one", "REFUSE-a", "two", "REFUSE-b", "three"):
        assert capture(message) is True
    assert stapel_alerts.flush(3) is False
    assert sorted(stored_messages()) == ["one", "three", "two"]
    assert [e["message"] for e in transport.buffer.peek()] == ["REFUSE-a", "REFUSE-b"]
    assert dropped == [] and transport.buffer.dropped == 0


def test_a_store_failure_is_kept_and_sent_again(wire, monkeypatch):
    real = views.record
    failures = {"left": 1}

    def _record(**kwargs):
        if kwargs["message"] == "flaky" and failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    # One attempt carries all three, in this thread.
    events = [transport.wire_event({"event_id": str(uuid.uuid4()), "message": m})
              for m in ("before", "flaky", "after")]
    assert transport.deliver(events, respect_backoff=False) is False
    assert sorted(stored_messages()) == ["after", "before"]
    assert [e["message"] for e in transport.buffer.peek()] == ["flaky"]
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(stored_messages()) == ["after", "before", "flaky"]


@pytest.mark.parametrize("status", [400, 401, 403, 413, 422, 429, 500, 503])
def test_a_whole_request_refusal_holds_the_batch_and_drops_nothing(wire, dropped, status):
    wire.plan = lambda index, body: status
    for i in range(5):
        assert capture(f"held-{i}") is True
    assert stapel_alerts.flush(3) is False
    assert [e["message"] for e in transport.buffer.peek()] == [f"held-{i}" for i in range(5)]
    assert dropped == [] and transport.buffer.dropped == 0


def test_an_answer_cannot_drop_events_it_was_not_sent(wire, monkeypatch):
    stranger = str(uuid.uuid4())
    monkeypatch.setattr(
        transport, "_post", lambda chunk: transport._Answer(refused={stranger: "invalid"})
    )
    batch = [{"event_id": str(uuid.uuid4()), "message": "mine"}]
    assert transport._send(batch, 100) == []
    assert transport.buffer.dropped == 0


# ── mixed versions ───────────────────────────────────────────────────────


def test_new_reporter_old_receiver_delivers_as_0_5_2(wire, dropped):
    wire.plan = lambda index, body: "old"
    for i in range(3):
        assert capture(f"to-old-{i}") is True
    assert stapel_alerts.flush(3) is True
    assert len(stored_messages()) == 3
    assert dropped == []


def test_new_reporter_old_receiver_holds_a_refused_batch_whole(wire, dropped):
    """The 0.5.2 receiver names nothing, so nothing is dropped: the batch is
    held and re-sent, as a 0.5.2 reporter does."""
    wire.plan = lambda index, body: "down"
    for message in ("one", "REFUSE-a", "two"):
        assert capture(message) is True
    assert stapel_alerts.flush(3) is False
    wire.plan = lambda index, body: "old"
    wire.refuse_if = lambda event: event.get("message", "").startswith("REFUSE")
    assert stapel_alerts.flush(3) is False
    assert stapel_alerts.flush(3) is False
    assert [e["message"] for e in transport.buffer.peek()] == ["one", "REFUSE-a", "two"]
    assert dropped == [] and stored_messages() == []


def test_old_reporter_new_receiver_matrix(wire):
    """What a 0.5.2-or-older reporter sends, and what it reads back: a 2xx
    is delivered, anything else is held. Exactly as before."""
    healthy = [_event(f"old-{i}", with_id=False) for i in range(3)]
    status, content = wire.post(_body(*healthy))
    answer = json.loads(content)
    assert status == 202
    assert (answer["accepted"], answer["ignored"], answer["unstorable"]) == (3, 0, 0)

    # A pre-0.5.2 poisoned batch (NaN, NUL, an int user id) is repaired.
    raw = (
        '{"events": [{"message": "nul\\u0000", "context": {"r": NaN}, "user_id": 7}]}'
    ).encode()
    status, _ = wire.post(raw)
    assert status == 202

    # One it cannot repair is refused whole, as before.
    status, _ = wire.post(_body(_event("x", with_id=False, occurred_at="never")))
    assert status == 400
    assert ErrorEvent.objects.count() == 4

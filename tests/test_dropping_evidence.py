"""What counts as evidence that an event, not the receiver, is bad.

The reporter drops an event refused ``invalid`` only when the SAME answer
newly stored another event of the chunk (``accepted``) AND the receiver
states the wire schema the reporter has (``schema`` == ``WIRE_SCHEMA``). A
duplicate, an ignored event or an event held for retry proves nothing about
the receiver's health; a receiver on another schema judges by another rule.

Every scenario that involves a receiver runs through the real reporter and
the real ``ReportView`` (``intake_harness``).
"""
import uuid

import pytest
from rest_framework import serializers

from stapel_alerts import transport, views
from stapel_alerts.serializers import MAX_BATCH, ReportEventSerializer, ReportSerializer

from .intake_harness import (  # noqa: F401 - fixture
    assert_each_stored_once,
    drain,
    stored_messages,
    wire_fixture,
)

pytestmark = pytest.mark.django_db(transaction=True)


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


def _invalid(message):
    return _payload(message, occurred_at="not a datetime")


def _retry_until_empty(rounds: int = 20) -> None:
    for _ in range(rounds):
        if not len(transport.buffer):
            return
        transport.deliver([], respect_backoff=False)
    raise AssertionError(f"still {len(transport.buffer)} event(s) held")


class _StricterEvent(ReportEventSerializer):
    """Another library version's wire serializer: a blank release refused."""

    release = serializers.CharField(required=False, allow_blank=False)


class _StricterReport(ReportSerializer):
    events = _StricterEvent(many=True, max_length=MAX_BATCH)


def _stricter_replica_on_even_calls(wire, monkeypatch, schema):
    real_post = wire.post
    calls = {"n": 0}

    def post(body, key=None):
        strict = calls["n"] % 2 == 0
        calls["n"] += 1
        with monkeypatch.context() as m:
            if strict:
                m.setattr(views, "ReportSerializer", _StricterReport)
                m.setattr(views.ReportView, "request_serializer_class", _StricterReport)
                m.setattr(views, "WIRE_SCHEMA", schema, raising=False)
            return real_post(body, key)

    wire.post = post
    return calls


def test_a_replica_on_a_stricter_schema_loses_no_healthy_event(wire, monkeypatch, dropped):
    """Version skew: one replica's library refuses a blank release as invalid.

    Half the events have one, so every request to that replica stores 32 and
    refuses 32 — "evidence" under a rule that ignores the schema."""
    payloads = [_payload(f"skew-{i}", release="" if i % 2 else "1.0") for i in range(64)]
    _stricter_replica_on_even_calls(wire, monkeypatch, schema=2)
    transport.deliver(payloads, respect_backoff=False)
    _retry_until_empty()
    assert_each_stored_once([p["message"] for p in payloads])
    assert dropped == [] and transport.buffer.dropped == 0


def test_a_replica_on_the_same_schema_is_believed(wire, monkeypatch, dropped):
    """The other side of the contract: the same schema number is the same
    rule, so its verdict is final (and the wire-schema pin keeps it so)."""
    from stapel_alerts.serializers import WIRE_SCHEMA

    good = _payload("same-0", release="1.0")
    blank = _payload("same-1", release="")
    _stricter_replica_on_even_calls(wire, monkeypatch, schema=WIRE_SCHEMA)
    assert transport.deliver([good, blank], respect_backoff=False) is True
    assert stored_messages() == ["same-0"]
    assert dropped == [("refused_invalid", 1.0)]


def test_a_duplicate_is_no_evidence(wire, dropped):
    """[A already delivered -> duplicate, B invalid]: nothing new was stored,
    so B is kept; it is dropped once it rides beside a newly stored event."""
    a = _payload("dup-a")
    assert transport.deliver([a], respect_backoff=False) is True
    b = _invalid("bad-b")
    transport.deliver([a, b], respect_backoff=False)
    assert [e["message"] for e in transport.buffer.peek()] == ["bad-b"]
    assert dropped == []
    c = _payload("new-c")
    assert transport.deliver([c], respect_backoff=False) is True
    assert sorted(stored_messages()) == ["dup-a", "new-c"]
    assert dropped == [("refused_invalid", 1.0)]
    assert len(transport.buffer) == 0


def test_an_event_held_for_retry_is_no_evidence(wire, monkeypatch, dropped):
    """[invalid, store_failed]: the receiver stored nothing; the invalid event
    is kept beside the one held for retry."""
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    bad, flaky = _invalid("bad"), _payload("flaky")
    assert transport.deliver([bad, flaky], respect_backoff=False) is False
    assert sorted(e["message"] for e in transport.buffer.peek()) == ["bad", "flaky"]
    assert dropped == []


def test_a_chunk_named_whole_with_an_invalid_event_is_a_whole_refusal(wire, monkeypatch, dropped):
    """[invalid, store_failed] names every event: a retry event is not a
    disposed one, so the chunk is held whole and the attempt stops there."""
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    batch = [_invalid("bad"), _payload("flaky"), _payload("after")]
    assert transport._send(batch, 2) == batch
    assert stored_messages() == [] and dropped == []
    assert transport.buffer.attempt_whole is True


def test_an_event_held_for_retry_is_no_evidence_beside_a_duplicate(wire, monkeypatch, dropped):
    """[A duplicate, B invalid, C store_failed]: nothing new was stored."""
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    a = _payload("dup-a")
    assert transport.deliver([a], respect_backoff=False) is True
    monkeypatch.setattr(views, "record", _record)
    transport.deliver([a, _invalid("bad"), _payload("flaky")], respect_backoff=False)
    assert sorted(e["message"] for e in transport.buffer.peek()) == ["bad", "flaky"]
    assert dropped == []


def test_an_ignored_event_is_no_evidence(wire, settings, dropped):
    """An ignore set is the receiver's configuration too."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "IGNORE_PATTERNS": ["noise"]}
    transport.deliver([_payload("noise here"), _invalid("bad")], respect_backoff=False)
    assert [e["message"] for e in transport.buffer.peek()] == ["bad"]
    assert dropped == []


@pytest.mark.parametrize("reason", ["rejected", "store_failed", "unknown", "unsupported"])
def test_a_refusal_for_any_reason_off_the_closed_list_is_kept(wire, monkeypatch, dropped, reason):
    """Beside a stored event, on the same schema: only ``invalid`` is final."""
    from stapel_alerts.serializers import WIRE_SCHEMA

    batch = [_payload("named"), _payload("stored")]
    monkeypatch.setattr(
        transport, "_post",
        lambda chunk: transport._Answer(
            refused={chunk[0]["event_id"]: reason}, accepted=1, schema=WIRE_SCHEMA
        ),
    )
    assert transport._send(batch, 100) == batch[:1]
    assert dropped == []


@pytest.mark.parametrize(
    "accepted, schema",
    [(0, "same"), (1, None), (1, "other"), (True, "same"), ("1", "same")],
    ids=["nothing-stored", "no-schema", "other-schema", "bool-count", "text-count"],
)
def test_an_answer_without_both_proofs_drops_nothing(wire, monkeypatch, dropped, accepted, schema):
    import json

    from stapel_alerts.serializers import WIRE_SCHEMA

    from .intake_harness import _Answer as Raw

    batch = [_payload("named"), _payload("other")]
    stated = {"same": WIRE_SCHEMA, "other": WIRE_SCHEMA + 1, None: None}[schema]

    def _post(chunk):
        body = {
            "accepted": accepted, "refused_events": [{"event_id": chunk[0]["event_id"], "reason": "invalid"}],
            "retry_events": [],
        }
        if stated is not None:
            body["schema"] = stated
        return transport._read_answer(207, Raw(207, json.dumps(body).encode()))

    monkeypatch.setattr(transport, "_post", _post)
    assert transport._send(batch, 100) == batch[:1]
    assert dropped == []

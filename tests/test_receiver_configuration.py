"""A receiver's configuration is never a verdict on the events.

A signal from the receiver says how THAT receiver is configured. The reporter
drops an event only on evidence a broken, misconfigured, older or partly
failing receiver cannot produce:

* the receiver refuses it in ``refused_events`` with a reason from the closed
  list ``transport.FINAL_REASONS`` (``invalid``), which the receiver decides
  with the library's own ``ReportEventSerializer`` — whose ``occurred_at`` is
  parsed by library code, never by ``REST_FRAMEWORK["DATETIME_INPUT_FORMATS"]``
  or the host's ``TIME_ZONE``;
* and some other event of the same chunk was disposed of.

What a host's ``request_serializer_class`` refuses is ``retry_events`` with
reason ``rejected``: kept, sent again (another replica takes it); beside
stored events the owner is not marked down, and the event is parked after
its bounds (``test_parking``). A 207 that refuses every event of a chunk
is a whole-request refusal: held, owner down, fallback. A drop that does
happen is in the fallback digest, not only a log line and a metric.

Every scenario runs through the real reporter (``_send``/``_post``) and the
real ``ReportView`` (``intake_harness``).
"""
import json
import uuid

import pytest
from django.test import override_settings
from rest_framework import serializers

import stapel_alerts
from stapel_alerts import _delivery, transport, views
from stapel_alerts._capture import capture
from stapel_alerts.serializers import ReportEventSerializer, ReportSerializer

from .intake_harness import (  # noqa: F401 - fixture
    assert_each_stored_once,
    drain,
    stored_messages,
    wire_fixture,
)

pytestmark = pytest.mark.django_db(transaction=True)

#: A project-wide DRF setting an owner may have for its own API.
FOREIGN_FORMATS = {"DATETIME_INPUT_FORMATS": ["%d.%m.%Y %H:%M"]}


class _StrictEvent(ReportEventSerializer):
    """A host's stricter event shape: refuses every event a reporter sends."""

    def validate_environment(self, value):
        if value not in ("prod", "staging"):
            raise serializers.ValidationError("unknown environment")
        return value


class _StrictReport(ReportSerializer):
    events = _StrictEvent(many=True)


class _PickyEvent(ReportEventSerializer):
    """A host's stricter event shape that refuses SOME events of a chunk."""

    def validate_message(self, value):
        if value[-1:] in "13579":
            raise serializers.ValidationError("not here")
        return value


class _PickyReport(ReportSerializer):
    events = _PickyEvent(many=True)


class _BatchRule(ReportSerializer):
    """A host rule on the batch as a whole, not on any one event."""

    def validate(self, attrs):
        if len(attrs["events"]) > 1:
            raise serializers.ValidationError("one event per request here")
        return attrs


@pytest.fixture
def fallbacks(monkeypatch):
    from stapel_alerts import fallback

    sent = []
    real = fallback.notify

    def _notify(subject, body):
        # The reporter's digests; the store's own issue notifications pass.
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


def _body(*events) -> bytes:
    return json.dumps({"events": list(events)}).encode()


def _event(message, **extra):
    return {"message": message, "event_id": str(uuid.uuid4()), **extra}


def _capture(n: int, prefix: str) -> list[str]:
    messages = [f"{prefix}-{i}" for i in range(n)]
    for message in messages:
        assert capture(message) is True
    return messages


def _replica(wire, monkeypatch, configure):
    """Route each request to the real receiver as *configure(index)* sets it
    up: ``(serializer_class, rest_framework_overrides)``."""
    real_post = wire.post
    calls = {"n": 0}

    def post(body, key=None):
        serializer_class, drf = configure(calls["n"])
        calls["n"] += 1
        monkeypatch.setattr(views.ReportView, "request_serializer_class", serializer_class)
        if drf:
            from django.conf import settings

            with override_settings(REST_FRAMEWORK={**getattr(settings, "REST_FRAMEWORK", {}), **drf}):
                return real_post(body, key)
        return real_post(body, key)

    wire.post = post
    return calls


# ── P1: a project-wide DRF setting on the owner ──────────────────────────


def test_p1_the_owners_datetime_input_formats_refuse_nothing(wire, settings, dropped, fallbacks):
    settings.REST_FRAMEWORK = {**getattr(settings, "REST_FRAMEWORK", {}), **FOREIGN_FORMATS}
    messages = _capture(64, "healthy")
    assert stapel_alerts.flush(5) is True
    assert_each_stored_once(messages)
    assert dropped == [] and fallbacks == []
    assert len(transport.buffer) == 0


def test_occurred_at_is_parsed_by_library_code(settings):
    settings.REST_FRAMEWORK = {**getattr(settings, "REST_FRAMEWORK", {}), **FOREIGN_FORMATS}
    settings.TIME_ZONE = "Europe/Berlin"
    field = ReportEventSerializer().fields["occurred_at"]
    # A naive time inside Berlin's spring-forward gap: UTC on the wire, valid.
    parsed = field.run_validation("2026-03-29T02:30:00")
    assert parsed.isoformat() == "2026-03-29T02:30:00+00:00"
    assert field.run_validation("2026-12-23T10:00:00+03:00").utcoffset().total_seconds() == 3 * 3600
    with pytest.raises(serializers.ValidationError):
        field.run_validation("23.12.2026 10:00")


def test_occurred_at_without_use_tz_is_naive(settings):
    settings.USE_TZ = False
    settings.TIME_ZONE = "UTC"
    parsed = ReportEventSerializer().fields["occurred_at"].run_validation("2026-12-23T10:00:00+00:00")
    assert parsed.tzinfo is None and parsed.hour == 10


# ── P2: one replica configured differently ───────────────────────────────


@pytest.mark.parametrize("n", [64, 1000])
@pytest.mark.parametrize("parity", [1, 0], ids=["odd-calls-strict", "even-calls-strict"])
@pytest.mark.parametrize(
    "strict",
    [
        pytest.param((_StrictReport, None), id="host-serializer-refuses-all"),
        pytest.param((_PickyReport, None), id="host-serializer-refuses-some"),
        pytest.param((ReportSerializer, FOREIGN_FORMATS), id="drf-datetime-formats"),
    ],
)
def test_p2_one_differently_configured_replica_loses_nothing(
    wire, settings, monkeypatch, dropped, n, parity, strict
):
    """Two replicas round-robin; one has a host setting the other has not.

    Held first, at the body floor, so every attempt is many requests and both
    replicas see every kind of chunk."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BATCH_MAX_BYTES": 8192}
    wire.plan = lambda index, body: "down"
    messages = _capture(n, f"p2-{parity}")
    assert stapel_alerts.flush(3) is False
    _replica(
        wire, monkeypatch,
        lambda i: strict if i % 2 == parity else (ReportSerializer, None),
    )
    wire.plan = lambda index, body: "ok"
    drain(rounds=400)
    assert_each_stored_once(messages)
    assert dropped == []


def test_p2_a_host_refusal_is_kept_beside_stored_events_without_an_outage(
    wire, settings, monkeypatch, dropped, fallbacks
):
    """The receiver stores the others: it is up, no outage digest; the kept
    event is parked after its bounds (test_parking)."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "FALLBACK_AFTER_MINUTES": 0}
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _PickyReport)
    # Held first, so one attempt carries all three (see the store-failure
    # test in test_rejection_signal for why that is deterministic).
    wire.plan = lambda index, body: "down"
    for message in ("one-0", "two-1", "three-2"):
        assert capture(message) is True
    assert stapel_alerts.flush(10) is False
    assert _delivery.wait_idle(10)
    fallbacks.clear()
    wire.plan = lambda index, body: "ok"
    assert stapel_alerts.flush(10) is False
    assert sorted(stored_messages()) == ["one-0", "three-2"]
    assert [e["message"] for e in transport.buffer.peek()] == ["two-1"]
    assert transport.buffer.down_since is None
    assert dropped == [] and transport.buffer.dropped == 0
    assert fallbacks == []
    # The host's configuration is fixed: the held event goes up.
    monkeypatch.setattr(views.ReportView, "request_serializer_class", ReportSerializer)
    drain()
    assert sorted(stored_messages()) == ["one-0", "three-2", "two-1"]


def test_the_receiver_names_a_host_refusal_rejected_for_retry(wire, monkeypatch):
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _PickyReport)
    odd = _event("odd-1")
    status, content = wire.post(_body(_event("even-0"), odd))
    assert status == 207, content
    answer = json.loads(content)
    assert answer["refused_events"] == [] and answer["refused"] == 0
    assert answer["retry_events"] == [
        {"event_id": odd["event_id"], "reason": "rejected", "fields": ["message"]}
    ]


def test_a_host_rule_on_the_batch_refuses_the_request_whole(wire, monkeypatch):
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _BatchRule)
    status, _ = wire.post(_body(_event("a"), _event("b")))
    assert status == 400
    assert stored_messages() == []


def test_an_id_less_event_a_host_refuses_keeps_the_whole_batch_400(wire, monkeypatch):
    monkeypatch.setattr(views.ReportView, "request_serializer_class", _PickyReport)
    status, _ = wire.post(_body({"message": "old-0"}, {"message": "old-1"}))
    assert status == 400
    assert stored_messages() == []


# ── whole-chunk refusals by id ───────────────────────────────────────────


def _invalid_payloads(*messages, occurred_at="not a datetime"):
    return [
        transport.wire_event({"event_id": str(uuid.uuid4()), "message": m, "occurred_at": occurred_at})
        for m in messages
    ]


def test_a_207_that_refuses_every_event_holds_the_chunk(wire, settings, dropped, fallbacks):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "FALLBACK_AFTER_MINUTES": 0}
    payloads = _invalid_payloads("bad-a", "bad-b")
    assert transport.deliver(payloads, respect_backoff=False) is False
    assert [e["message"] for e in transport.buffer.peek()] == ["bad-a", "bad-b"]
    assert transport.buffer.down_since is not None
    assert dropped == [] and transport.buffer.dropped == 0
    assert fallbacks and "refuses every event" in fallbacks[-1][0], fallbacks


def test_an_answer_naming_every_event_of_the_chunk_drops_none(wire, monkeypatch, dropped):
    batch = [{"event_id": str(uuid.uuid4()), "message": f"m{i}"} for i in range(3)]
    monkeypatch.setattr(
        transport, "_post",
        lambda chunk: transport._Answer(refused={e["event_id"]: "invalid" for e in chunk}),
    )
    assert transport._send(batch, 100) == batch
    assert dropped == [] and transport.buffer.dropped == 0


def test_a_refusal_for_a_reason_off_the_closed_list_is_kept(wire, monkeypatch, dropped):
    batch = [{"event_id": str(uuid.uuid4()), "message": f"m{i}"} for i in range(3)]
    monkeypatch.setattr(
        transport, "_post",
        lambda chunk: transport._Answer(refused={chunk[0]["event_id"]: "unsupported"}),
    )
    assert transport._send(batch, 100) == batch[:1]
    assert dropped == []


def test_an_intrinsic_refusal_beside_a_stored_event_is_dropped_and_digested(
    wire, settings, dropped, fallbacks
):
    """The one case a drop is allowed, and it is loud: the digest names it."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "FALLBACK_AFTER_MINUTES": 0}
    good = transport.wire_event({"event_id": str(uuid.uuid4()), "message": "good"})
    payloads = [good] + _invalid_payloads("bad-date")
    assert transport.deliver(payloads, respect_backoff=False) is True
    assert stored_messages() == ["good"]
    assert len(transport.buffer) == 0
    assert dropped == [("refused_invalid", 1.0)]
    assert len(fallbacks) == 1, fallbacks
    subject, body = fallbacks[0]
    assert "refused 1 event(s) for good (invalid: 1)" in subject
    assert "bad-date" in body


def test_the_refusal_digest_is_throttled_and_carries_the_count(wire, settings, fallbacks):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "FALLBACK_AFTER_MINUTES": 60}
    for i in range(3):
        good = transport.wire_event({"event_id": str(uuid.uuid4()), "message": f"good-{i}"})
        assert transport.deliver([good] + _invalid_payloads(f"bad-{i}"), respect_backoff=False)
    assert len(fallbacks) == 1
    assert transport.buffer.refused_pending == 2
    transport.buffer.last_refused_digest -= 3601
    good = transport.wire_event({"event_id": str(uuid.uuid4()), "message": "good-x"})
    transport.deliver([good], respect_backoff=False)
    assert len(fallbacks) == 2 and "refused 2 event(s)" in fallbacks[1][0]


# ── mixed versions and failures ──────────────────────────────────────────


@pytest.mark.parametrize("n", [64, 1000])
def test_an_old_replica_beside_a_new_one_loses_and_doubles_nothing(wire, settings, n):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BATCH_MAX_BYTES": 8192}
    wire.plan = lambda index, body: "down"
    messages = _capture(n, "mixed")
    assert stapel_alerts.flush(3) is False
    offset = len(wire.bodies)
    wire.plan = lambda index, body: "old" if (index - offset) % 2 else "ok"
    drain(rounds=200)
    assert_each_stored_once(messages)
    assert "old" in wire.outcomes[offset:]


def test_a_store_that_cannot_write_holds_everything(wire, monkeypatch, dropped):
    real = views.record
    down = {"yes": True}

    def _record(**kwargs):
        if down["yes"]:
            raise RuntimeError("database is down")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    messages = _capture(5, "db-down")
    assert stapel_alerts.flush(3) is False
    assert [e["message"] for e in transport.buffer.peek()] == messages
    assert transport.buffer.last_status == 422
    down["yes"] = False
    drain()
    assert_each_stored_once(messages)

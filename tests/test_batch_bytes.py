"""A request body is bounded by bytes, and a 413 shrinks it instead of holding it.

``BATCH_MAX_BYTES`` (512 000 by default, under the 1 MiB a stock nginx
accepts) bounds every ``POST /report`` body. A proxy with a smaller limit
answers 413: a request of several events is halved (the limit is learned, down
to ``MIN_BATCH_BYTES``) and the same events go again in smaller requests. The
learned limit grows back: it doubles after ``RECOVER_AFTER`` delivered
requests and is forgotten at ``BATCH_MAX_BYTES``.

An event is never cut because of a learned limit: one that does not fit it
goes alone, uncut, and one refused alone with a 413 is held — the attempt
goes on without it — until the path takes it. Only an event bigger than
``BATCH_MAX_BYTES`` itself is sent as a cut copy (``transport.fit_event``),
and every text field is bounded at capture to the store's own column, so a
cut copy always fits the floor. A body at the floor refused with 413 is a
refusal of everything: held.
"""
import json
import uuid

import pytest

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.conf import DEFAULTS
from stapel_alerts.models import ErrorEvent

from .intake_harness import assert_each_stored_once, drain, stored_messages, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _proxy(limit: int):
    return lambda index, body: 413 if len(body) > limit else "ok"


def _capture_sized(n: int, size: int, prefix: str = "sized") -> list[str]:
    messages = [f"{prefix}-{i}" for i in range(n)]
    for message in messages:
        assert capture(message, context={"blob": "x" * size}) is True
    return messages


def _event(message: str, context: dict) -> dict:
    return transport.wire_event(
        {"event_id": str(uuid.uuid4()), "message": message, "context": context}
    )


def test_the_default_is_below_common_proxy_limits():
    assert 64_000 <= DEFAULTS["BATCH_MAX_BYTES"] < 1_048_576


def test_every_request_fits_the_configured_bound(wire, settings):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BATCH_MAX_BYTES": 50_000}
    wire.plan = _proxy(50_000)
    messages = _capture_sized(40, 1_500)
    drain()
    assert_each_stored_once(messages)
    assert max(len(b) for b in wire.bodies) <= 50_000
    assert 413 not in wire.outcomes


def test_a_413_halves_the_request_and_drops_nothing(wire):
    """A proxy at 60 kB in front of a reporter at the 512 kB default."""
    wire.plan = lambda index, body: "down"
    messages = _capture_sized(30, 1_900)
    assert stapel_alerts.flush(3) is False
    wire.plan = _proxy(60_000)
    drain()
    assert_each_stored_once(messages)
    assert wire.outcomes.count(413) <= 4, wire.outcomes
    assert 0 < transport.buffer.max_bytes <= 60_000
    assert transport.buffer.dropped == 0


def test_an_event_bigger_than_the_configured_bound_is_cut_to_it(wire, settings):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BATCH_MAX_BYTES": 20_000}
    context = {f"k{i}": "y" * 1_900 for i in range(100)}
    assert capture("huge", context=context) is True
    drain()
    row = ErrorEvent.objects.get()
    assert row.message == "huge"
    assert "<truncated>" in json.dumps(row.context)
    assert all(len(b) <= 20_000 for b in wire.bodies)


def test_an_event_that_fits_the_bound_but_not_the_proxy_is_held_uncut(wire, settings):
    """The proxy's limit may be a reload: the event is held whole and the
    events behind it go through. The owner is not marked down for it: the
    same receiver stores everything else (it is parked after its bounds,
    test_parking)."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "FALLBACK_AFTER_MINUTES": 0}
    big = {f"k{i}": "y" * 1_900 for i in range(20)}
    wire.plan = _proxy(20_000)
    behind = [f"behind-{i}" for i in range(5)]
    # One attempt carries them all: how captures split into worker cycles
    # must not decide whether "big" was ever attempted alone.
    events = [_event("big", big)] + [_event(m, {"blob": "x" * 100}) for m in behind]
    assert transport.deliver(events, respect_backoff=False) is False
    assert [e["message"] for e in transport.buffer.peek()] == ["big"]
    assert sorted(m for m in stored_messages()) == sorted(behind)
    assert list(transport.buffer.kept_reasons.values()) == ["413"]
    assert transport.buffer.down_since is None
    wire.plan = lambda index, body: "ok"
    assert transport.deliver([], respect_backoff=False, force=True) is True
    row = ErrorEvent.objects.get(message="big")
    assert row.context == big, "stored uncut"


def test_one_transient_413_cuts_no_trace_and_the_limit_grows_back(wire):
    """P4/P10: a proxy reload answers one 413; the events after it are
    stored whole and the learned limit returns to the configured bound."""
    trace = "Traceback (most recent call last):\n" + "".join(
        f'  File "/app/svc/module_{f}.py", line {f}, in handler_{f}\n    work_{f}()  # {"x" * 40}\n'
        for f in range(200)
    ) + "ValueError: boom"
    wire.plan = [413]

    def _deliver(message):
        return transport.deliver([transport.wire_event({
            "event_id": str(uuid.uuid4()), "trace": trace, "message": message,
            "context": {"k": "v" * 1500}, "exc_class": "ValueError",
        })], respect_backoff=False)

    _deliver("before")
    for i in range(3):
        _deliver(f"together-{i}")
    for i in range(40):
        _deliver(f"after-{i}")
    traces = list(ErrorEvent.objects.values_list("trace", flat=True))
    assert len(traces) == 44
    assert all(t == trace for t in traces), "no trace was cut"
    assert transport.buffer.max_bytes == 0
    assert transport._batch_limit() == DEFAULTS["BATCH_MAX_BYTES"]


def test_a_413_on_several_events_halves_the_limit_once(wire):
    """Halved from the refused body, not dropped to the floor."""
    wire.plan = lambda index, body: "down"
    messages = _capture_sized(30, 1_900)
    assert stapel_alerts.flush(3) is False
    refused = []
    wire.plan = lambda index, body: (refused.append(len(body)) or 413) if not refused else "ok"
    drain()
    assert_each_stored_once(messages)
    assert transport.buffer.max_bytes == refused[0] // 2
    assert transport.buffer.max_bytes > transport.MIN_BATCH_BYTES


def test_the_limit_doubles_after_recover_after_delivered_requests(wire):
    transport.buffer.max_bytes = transport.MIN_BATCH_BYTES
    for i in range(transport.RECOVER_AFTER - 1):
        assert capture(f"r-{i}") is True
        assert stapel_alerts.flush(3) is True
    assert transport.buffer.max_bytes == transport.MIN_BATCH_BYTES
    assert capture("r-last") is True
    assert stapel_alerts.flush(3) is True
    assert transport.buffer.max_bytes == 2 * transport.MIN_BATCH_BYTES


def test_a_drain_from_the_floor_is_not_a_request_per_handful(wire):
    """P4b: 1000 ordinary events held while the limit sat at the floor."""
    transport.buffer.max_bytes = transport.MIN_BATCH_BYTES
    wire.plan = lambda index, body: "down"
    messages = [f"evt-{i}" for i in range(1000)]
    for message in messages:
        assert capture(message, context={"request": {"path": "/a/b", "headers": {"ua": "x" * 300}}})
    assert stapel_alerts.flush(5) is False
    wire.plan = lambda index, body: "ok"
    before = len(wire.bodies)
    drain()
    assert_each_stored_once(messages)
    assert len(wire.bodies) - before <= 40, len(wire.bodies) - before


def test_an_oversized_request_path_cannot_block_the_buffer(wire, settings):
    """P6: a 9 kB client-chosen path behind a 9000-byte proxy, at the floor."""
    transport.buffer.max_bytes = transport.MIN_BATCH_BYTES
    wire.plan = _proxy(9000)
    assert capture("big path", request_path="/p/" + "a" * 9000) is True
    behind = [f"behind-{i}" for i in range(20)]
    for message in behind:
        assert capture(message) is True
    drain()
    assert_each_stored_once(["big path"] + behind)
    row = ErrorEvent.objects.get(message="big path")
    assert len(row.request_path) == 512 and row.request_path.endswith("…")


def test_every_text_field_is_bounded_at_capture_as_the_store_bounds_it():
    from stapel_alerts.services import MAX_TRACE

    event = transport.wire_event({
        "message": "m" * (MAX_TRACE + 10), "trace": "t" * (MAX_TRACE + 10),
        "request_path": "/" + "p" * 600, "release": "r" * 100, "trace_id": "i" * 100,
        "service": "s" * 100, "exc_class": "E" * 200, "environment": "e" * 50,
    })
    assert len(event["message"]) == len(event["trace"]) == MAX_TRACE
    lengths = {k: len(event[k]) for k in ("request_path", "release", "trace_id", "service", "exc_class", "environment")}
    assert lengths == {
        "request_path": 512, "release": 64, "trace_id": 64, "service": 64,
        "exc_class": 128, "environment": 32,
    }
    assert transport.wire_event(event) == event, "idempotent: the store's cut is a no-op"


def test_any_captured_event_fits_the_floor_once_cut():
    """The worst case: every text field at its bound, in characters JSON
    escapes to twelve bytes each."""
    wide = "\U0001F600"
    event = transport.wire_event({
        "event_id": str(uuid.uuid4()),
        "message": wide * 70_000, "trace": wide * 70_000, "request_path": wide * 600,
        "release": wide * 100, "trace_id": wide * 100, "service": wide * 100,
        "exc_class": wide * 200, "environment": wide * 50, "level": wide * 20, "kind": wide * 20,
        "context": {wide * 10: wide * 2_000, "n": [wide * 100] * 50},
    })
    fitted = transport.fit_event(event, transport.MIN_BATCH_BYTES - transport._BODY_OVERHEAD)
    assert transport._body_bytes([fitted]) <= transport.MIN_BATCH_BYTES
    assert fitted["event_id"] == event["event_id"]


def test_the_trace_is_first_cut_to_what_the_store_keeps():
    """Step one of the cut changes nothing stored: the trace to MAX_TRACE,
    no marker, the rest untouched."""
    from stapel_alerts.services import MAX_TRACE

    payload = {"event_id": str(uuid.uuid4()), "message": "m", "trace": "t" * (MAX_TRACE + 30_000),
               "context": {"a": "b" * 1_000}}
    fitted = transport.fit_event(payload, MAX_TRACE + 2_000)
    assert fitted["trace"] == "t" * MAX_TRACE
    assert fitted["context"] == payload["context"] and fitted["message"] == "m"


def test_a_huge_trace_and_message_are_cut_last(wire):
    trace = "Traceback (most recent call last):\n" + "  frame\n" * 20_000 + "ValueError: boom"
    payload = {"event_id": "6f1c3f0e-5d0a-4c55-9a43-1f3c7c2b9d01", "message": "m" * 40_000,
               "trace": trace, "context": {"a": 1}}
    fitted = transport.fit_event(payload, 16_000)
    assert transport._event_bytes(fitted) <= 16_000
    assert fitted["event_id"] == payload["event_id"]
    assert fitted["context"] == {"a": 1}
    assert fitted["trace"].startswith("Traceback") and fitted["trace"].endswith("<truncated>")


def test_a_413_for_everything_is_held_after_a_bounded_number_of_requests(wire):
    wire.plan = lambda index, body: "down"
    _capture_sized(200, 100)
    assert stapel_alerts.flush(3) is False
    wire.plan = lambda index, body: 413
    wire.bodies.clear()
    assert stapel_alerts.flush(3) is False
    assert len(transport.buffer) == 200
    # One attempt: halvings down to the floor, then the floor's refusal.
    assert len(wire.bodies) <= 4, [len(b) for b in wire.bodies]
    assert transport.buffer.max_bytes == transport.MIN_BATCH_BYTES
    assert transport.buffer.dropped == 0


def test_a_cut_copy_keeps_redaction_and_counts_bytes_as_the_encoder_does():
    """P7: Cyrillic text (two bytes a character in UTF-8, six escaped)."""
    event = transport.wire_event({
        "event_id": str(uuid.uuid4()), "message": "ошибка " * 3000,
        "context": {"password": "***", "deep": {"token": "***", "note": "п" * 1999}},
    })
    cut = transport.fit_event(event, 8000)
    assert transport._body_bytes([cut]) == len(transport._encode([cut]))
    assert transport._body_bytes([cut]) <= 8000 + transport._BODY_OVERHEAD
    assert cut["context"]["password"] == "***"
    assert cut["event_id"] == event["event_id"]

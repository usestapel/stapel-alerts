"""A request body is bounded by bytes, and a 413 shrinks it instead of holding it.

``BATCH_MAX_BYTES`` (512 000 by default, under the 1 MiB a stock nginx
accepts) bounds every ``POST /report`` body. A proxy with a smaller limit
answers 413: the reporter halves its limit (remembered for the process, down
to ``MIN_BATCH_BYTES``) and sends the same events again in smaller requests,
dropping nothing. An event too big to fit alone is sent as a cut copy
(``transport.fit_event``: trace to what the store keeps, the context walked
again under a halving budget, then trace and message halved) — never held
for ever and never dropped. Only a request at the floor that still gets 413
is held, like any refusal.
"""
import json

import pytest

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.conf import DEFAULTS
from stapel_alerts.models import ErrorEvent

from .intake_harness import assert_each_stored_once, drain, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _proxy(limit: int):
    return lambda index, body: 413 if len(body) > limit else "ok"


def _capture_sized(n: int, size: int, prefix: str = "sized") -> list[str]:
    messages = [f"{prefix}-{i}" for i in range(n)]
    for message in messages:
        assert capture(message, context={"blob": "x" * size}) is True
    return messages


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


def test_an_event_too_big_alone_is_cut_to_fit_not_held(wire):
    context = {f"k{i}": "y" * 1_900 for i in range(100)}
    assert capture("huge", context=context) is True
    wire.plan = _proxy(20_000)
    drain()
    row = ErrorEvent.objects.get()
    assert row.message == "huge"
    assert "<truncated>" in json.dumps(row.context)
    sent = [json.loads(b)["events"][0] for b in wire.bodies if len(b) <= 20_000]
    assert sent and all(e["event_id"] == sent[0]["event_id"] for e in sent)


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
    _capture_sized(10, 100)
    assert stapel_alerts.flush(3) is False
    wire.plan = lambda index, body: 413
    wire.bodies.clear()
    assert stapel_alerts.flush(3) is False
    assert len(transport.buffer) == 10
    # One attempt: the first request, then at most six halvings to the floor.
    assert len(wire.bodies) <= 7, len(wire.bodies)
    assert transport.buffer.max_bytes == transport.MIN_BATCH_BYTES
    assert transport.buffer.dropped == 0

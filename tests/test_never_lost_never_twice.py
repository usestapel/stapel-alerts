"""Healthy events are never lost and never stored twice — whatever the network does.

Every scenario captures N distinct healthy events in reporter mode, lets the
scripted network (``intake_harness.Wire``) misbehave, flushes until nothing
is held, and asserts the invariant on the store: each event is exactly one
row, and the issues' counters add up to N.

A refusal before the store (a misconfigured replica's 400, a proxy's 503,
nothing answering) is held and re-sent. A store whose answer is lost (a
timeout after the write, an outage that begins while the answer travels) is
re-sent too, and the receiver's duplicate check makes the second arrival a
no-op.
"""
import pytest

import stapel_alerts
from stapel_alerts._capture import capture

from .intake_harness import assert_each_stored_once, drain, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _capture(n: int, prefix: str) -> list[str]:
    messages = [f"{prefix}-{i}" for i in range(n)]
    for message in messages:
        assert capture(message, context={"n": message}) is True
    return messages


@pytest.mark.parametrize(
    "script",
    [
        pytest.param(["lost"], id="timeout-after-store"),
        pytest.param(["lost", "lost", "lost"], id="three-lost-answers"),
        # 250 events = three chunks: the first lands, the outage begins while
        # the second's answer travels, the rest find nothing.
        pytest.param(["ok", "lost", "down", "down"], id="outage-starts-mid-attempt"),
        # Nothing answers, then the receiver is back while a request is in
        # flight: stored, but the answer is the old failure.
        pytest.param(["down", "down", 503, "lost", "ok", "lost"], id="outage-ends-mid-attempt"),
        pytest.param([503, "ok", 400, "lost", 413, "ok"], id="mixed-refusals"),
    ],
)
def test_a_scripted_network_loses_nothing_and_doubles_nothing(wire, script):
    wire.plan = list(script)
    messages = _capture(250, "scripted")
    drain()
    assert_each_stored_once(messages)


@pytest.mark.parametrize("n", [64, 1000])
@pytest.mark.parametrize("parity", [1, 0], ids=["odd-calls-refused", "even-calls-refused"])
@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(400, id="replica-refuses-before-store"),
        pytest.param("lost", id="replica-stores-then-times-out"),
    ],
)
def test_alternating_replicas(wire, settings, n, parity, refusal):
    """Two replicas behind one URL, round-robin; one of them is broken.

    The events are held first and the body bound is the floor, so every
    attempt is several requests and both replicas are reached whatever the
    worker's timing."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BATCH_MAX_BYTES": 8192}
    wire.plan = lambda index, body: "down"
    messages = _capture(n, f"replica-{parity}")
    assert stapel_alerts.flush(3) is False
    offset = len(wire.bodies)
    wire.plan = lambda index, body: refusal if (index - offset) % 2 == parity else "ok"
    drain(rounds=200)
    assert_each_stored_once(messages)
    assert refusal in wire.outcomes[offset:], wire.outcomes[offset:]

"""Only an answer that can be read whole says anything was stored.

``202`` is "every event was disposed of" in every receiver version, with or
without a readable body (0.5.2's has no lists). ``207`` is acted on only when
its body reads whole and carries both lists, every entry an object with an
``event_id``; a cut body, a proxy's page or a missing list holds the chunk
whole (re-sending is safe: the ledger makes the second arrival a duplicate).
A 2xx no receiver answers (200, 204, ...) is no evidence either: held.
"""
import http.client
import json

import pytest

import stapel_alerts
from stapel_alerts import transport, views
from stapel_alerts._capture import capture

from .intake_harness import _Answer, assert_each_stored_once, drain, wire_fixture  # noqa: F401

pytestmark = pytest.mark.django_db(transaction=True)


def _flaky_store(monkeypatch, message="flaky"):
    real = views.record
    left = {"n": 1}

    def _record(**kwargs):
        if kwargs["message"] == message and left["n"]:
            left["n"] -= 1
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)


def _answers(wire, monkeypatch, rewrite):
    """The real receiver answers; *rewrite(status, body)* is what arrives."""
    real_call = type(wire).__call__
    seen = []

    def call(self, request, timeout=None):
        answer = real_call(self, request, timeout)
        seen.append(answer.status)
        return rewrite(answer.status, answer._body) if not seen[1:] else answer

    monkeypatch.setattr(type(wire), "__call__", call)
    return seen


def _hold(wire, *messages):
    """Capture *messages* while nothing answers, so one request carries them all."""
    wire.plan = lambda index, body: "down"
    for message in messages:
        assert capture(message) is True
    assert stapel_alerts.flush(3) is False
    wire.plan = lambda index, body: "ok"


class _CutBody(_Answer):
    def read(self, *args):
        raise http.client.IncompleteRead(b'{"accepted": 2, "retry', 200)


def test_p3_a_207_whose_body_is_cut_holds_the_chunk(wire, monkeypatch):
    _flaky_store(monkeypatch)
    seen = _answers(wire, monkeypatch, lambda status, body: _CutBody(status, body))
    _hold(wire, "before", "flaky", "after")
    assert stapel_alerts.flush(3) is False
    assert seen[0] == 207
    assert [e["message"] for e in transport.buffer.peek()] == ["before", "flaky", "after"]
    assert transport.buffer.last_status == 207
    drain()
    assert_each_stored_once(["before", "flaky", "after"])


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"<html>gateway</html>", id="not-json"),
        pytest.param(b"[]", id="not-an-object"),
        pytest.param(b'{"accepted": 2, "refused_events": []}', id="retry-list-missing"),
        pytest.param(b'{"refused_events": [], "retry_events": {}}', id="retry-not-a-list"),
        pytest.param(b'{"refused_events": [], "retry_events": [{"reason": "store_failed"}]}', id="entry-without-id"),
        pytest.param(b'{"refused_events": [], "retry_events": ["x"]}', id="entry-not-an-object"),
        pytest.param(b"", id="empty"),
    ],
)
def test_a_207_without_the_expected_structure_holds_the_chunk(wire, monkeypatch, body):
    _flaky_store(monkeypatch)
    _answers(wire, monkeypatch, lambda status, _: _Answer(status, body))
    _hold(wire, "before", "flaky", "after")
    assert stapel_alerts.flush(3) is False
    assert len(transport.buffer) == 3
    drain()
    assert_each_stored_once(["before", "flaky", "after"])


def test_a_202_whose_body_cannot_be_read_is_delivered(wire, monkeypatch):
    """An old receiver's 202 has no lists; a 202 never names an event."""
    seen = _answers(wire, monkeypatch, lambda status, body: _CutBody(status, body))
    _hold(wire, "a", "b")
    assert stapel_alerts.flush(3) is True
    assert seen[0] == 202
    assert len(transport.buffer) == 0
    assert_each_stored_once(["a", "b"])


@pytest.mark.parametrize("status", [200, 201, 204])
def test_a_2xx_no_receiver_answers_holds_the_chunk(wire, monkeypatch, status):
    """A misrouted OWNER_URL (an SPA, a health page) answering 200 stored nothing."""
    monkeypatch.setattr(
        type(wire), "__call__", lambda self, request, timeout=None: _Answer(status, b"{}")
    )
    assert capture("held") is True
    assert stapel_alerts.flush(3) is False
    assert [e["message"] for e in transport.buffer.peek()] == ["held"]
    assert transport.buffer.last_status == status


def test_a_readable_207_is_settled_per_event(wire, monkeypatch):
    _flaky_store(monkeypatch)
    _hold(wire, "before", "flaky", "after")
    assert stapel_alerts.flush(3) is False
    assert [e["message"] for e in transport.buffer.peek()] == ["flaky"]


def test_read_answer_reads_both_lists():
    body = {
        "refused_events": [{"event_id": "a", "reason": "invalid"}],
        "retry_events": [{"event_id": "b", "reason": "rejected"}],
    }
    answer = transport._read_answer(207, _Answer(207, json.dumps(body).encode()))
    assert answer.refused == {"a": "invalid"} and answer.retry == {"b": "rejected"}


@pytest.mark.parametrize("schema", [True, False, "1", 1.0, None, [1]])
def test_a_schema_that_is_not_an_int_states_no_schema(schema):
    body = {"accepted": 1, "schema": schema, "refused_events": [], "retry_events": []}
    answer = transport._read_answer(207, _Answer(207, json.dumps(body).encode()))
    assert answer is not None and answer.schema is None

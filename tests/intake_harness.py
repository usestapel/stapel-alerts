"""A reporter wired to the REAL receiver, with a scripted network in between.

``urlopen`` is routed into the Django test client, so the reporter's real
``_post`` (encoding, status handling, body parsing) and the real
``POST /report`` (repair, validation, the store) both run. What the network
does to each call is a script:

``"ok"``        the receiver answers; the reporter reads its answer.
``"lost"``      the receiver stores, the answer never arrives (a timeout).
``"down"``      nothing answers (connection refused); nothing is stored.
``<int>``       a proxy or a misconfigured replica answers that status
                before the receiver; nothing is stored.
``"old"``       a 0.5.2 receiver: whole-batch 400 when any event is refused,
                no duplicate check, a ``{accepted, ignored, unstorable}`` body.

``wire.plan`` is a callable ``(call_index, body) -> outcome`` or a list
(consumed in order; ``"ok"`` once it runs out). ``wire.bodies`` keeps every
encoded body as the reporter sent it, byte for byte.
"""
from __future__ import annotations

import io
import json
import threading
import urllib.error

import pytest

from stapel_alerts import transport
from stapel_alerts.models import Service

REPORTER = "svc-billing"


class _Answer:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def read(self, *args):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _error(url: str, status: int, body: bytes = b"{}"):
    return urllib.error.HTTPError(url, status, "refused", {}, io.BytesIO(body))


class Wire:
    def __init__(self, key: str):
        from rest_framework.test import APIClient

        self.key = key
        self.client_factory = APIClient
        self.plan = []
        self.bodies: list[bytes] = []
        self.outcomes: list = []
        #: An event refused by the "old" receiver stub and by ``refuse_if``.
        self.refuse_if = None
        self._lock = threading.Lock()

    def _next(self, index: int, body: bytes):
        if callable(self.plan):
            return self.plan(index, body)
        with self._lock:
            return self.plan.pop(0) if self.plan else "ok"

    def post(self, body: bytes, key: str | None = None):
        """The real receiver, as a reporter with *key* reaches it."""
        response = self.client_factory().post(
            "/alerts/api/v1/report",
            data=body,
            content_type="application/json",
            HTTP_X_SERVICE_KEY=key or self.key,
        )
        return response.status_code, response.content

    def __call__(self, request, timeout=None):
        body = request.data
        with self._lock:
            index = len(self.bodies)
            self.bodies.append(body)
        outcome = self._next(index, body)
        with self._lock:
            self.outcomes.append(outcome)
        key = request.headers.get("X-service-key")
        if outcome == "down":
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        if isinstance(outcome, int):
            raise _error(request.full_url, outcome)
        if outcome == "old":
            return self._old_receiver(request, body, key)
        status, content = self.post(body, key)
        if outcome == "lost":
            raise TimeoutError("timed out")
        if 200 <= status < 300:
            return _Answer(status, content)
        raise _error(request.full_url, status, content)

    def _old_receiver(self, request, body: bytes, key):
        """0.5.2's answers: refuse the whole batch for one bad event; store
        without a duplicate check; the body has no per-event list."""
        events = json.loads(body)["events"]
        if self.refuse_if and any(self.refuse_if(e) for e in events):
            raise _error(request.full_url, 400)
        stripped = [{k: v for k, v in e.items() if k != "event_id"} for e in events]
        status, content = self.post(json.dumps({"events": stripped}).encode(), key)
        answer = json.loads(content)
        old = {k: answer[k] for k in ("accepted", "ignored", "unstorable")}
        return _Answer(202 if status in (202, 207) else status, json.dumps(old).encode())


def reporter_settings(key: str, **extra) -> dict:
    return {
        "SERVICE": REPORTER,
        "RATE_LIMIT": 1_000_000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": key,
        "NOTIFY": "none",
        "FALLBACK_AFTER_MINUTES": 60,
        "RETRY_BACKOFF": [],
        # Every event row is kept, so "stored once" can be counted by row.
        "EVENTS_PER_ISSUE": 1_000_000,
        "BUFFER_MAX": 5000,
        "QUEUE_MAX": 5000,
        **extra,
    }


@pytest.fixture(name="wire")
def wire_fixture(settings, monkeypatch):
    _, key = Service.create_with_key(REPORTER)
    settings.STAPEL_ALERTS = reporter_settings(key)
    state = Wire(key)
    monkeypatch.setattr(transport.urllib.request, "urlopen", state)
    return state


def drain(rounds: int = 50, timeout: float = 5.0) -> int:
    """Flush until nothing is held; return the number of flushes it took."""
    import stapel_alerts

    for n in range(1, rounds + 1):
        stapel_alerts.flush(timeout)
        if len(transport.buffer) == 0 and stapel_alerts.flush(timeout):
            return n
    raise AssertionError(f"still {len(transport.buffer)} event(s) held after {rounds} flushes")


def stored_messages() -> list[str]:
    from stapel_alerts.models import ErrorEvent

    return list(ErrorEvent.objects.values_list("message", flat=True))


def assert_each_stored_once(messages, *, issue_total: int | None = None) -> None:
    """Every message is a row exactly once, and the counters agree."""
    from collections import Counter

    from django.db.models import Sum

    from stapel_alerts.models import Issue

    rows = Counter(stored_messages())
    missing = [m for m in messages if rows[m] == 0]
    doubled = {m: n for m, n in rows.items() if n > 1}
    assert not missing, f"lost {len(missing)}: {missing[:5]}"
    assert not doubled, f"stored twice: {list(doubled.items())[:5]}"
    total = Issue.objects.aggregate(n=Sum("count"))["n"] or 0
    assert total == (issue_total if issue_total is not None else len(messages)), total

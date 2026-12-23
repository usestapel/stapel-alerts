"""``ATOMIC_REQUESTS`` on the owner does not wrap the report endpoint.

``ReportView`` is non-atomic (``ReportView.as_view``): every event is stored
in a transaction of its own, which takes at most one issue lock, so two
batches that touch the same issues in opposite order cannot deadlock, and no
request holds locks for the length of a batch. The Sentry forward and the
notifications run after the commit, never under the lock.
"""
import json
import threading
import uuid

import pytest
from django.db import connection, connections
from django.db.models import Sum

from stapel_alerts import views
from stapel_alerts.models import ErrorEvent, Issue

from .intake_harness import wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def atomic_requests(settings):
    """``ATOMIC_REQUESTS = True`` on every database, as a host may set it."""
    saved = {}
    for conn in connections.all():
        saved[conn.alias] = conn.settings_dict.get("ATOMIC_REQUESTS", False)
        conn.settings_dict["ATOMIC_REQUESTS"] = True
    yield
    for conn in connections.all():
        conn.settings_dict["ATOMIC_REQUESTS"] = saved.get(conn.alias, False)


def _event(message):
    return {
        "message": message,
        "event_id": str(uuid.uuid4()),
        "trace": f'Traceback (most recent call last):\n  File "/app/{message}.py", line 1, in f\nKeyError: {message}',
    }


def test_the_report_view_is_not_atomic(wire, atomic_requests, monkeypatch):
    real = views.record
    seen = []

    def _record(**kwargs):
        seen.append(connection.in_atomic_block)
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    status, _ = wire.post(json.dumps({"events": [_event("a"), _event("b")]}).encode())
    assert status == 202
    assert seen == [False, False]


def test_one_store_failure_does_not_roll_back_the_rest_under_atomic_requests(wire, atomic_requests, monkeypatch):
    real = views.record

    def _record(**kwargs):
        if kwargs["message"] == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(views, "record", _record)
    status, content = wire.post(json.dumps({"events": [_event("a"), _event("flaky")]}).encode())
    assert status == 207, content
    assert list(ErrorEvent.objects.values_list("message", flat=True)) == ["a"]


def test_the_sentry_forward_runs_after_the_commit(wire, settings, monkeypatch):
    from stapel_alerts import sentry

    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "SENTRY_DSN": "https://k@sentry.example/1"}
    during = []

    def _forward(event):
        during.append(connection.in_atomic_block)
        return "sentry-1"

    monkeypatch.setattr(sentry, "forward", _forward)
    status, _ = wire.post(json.dumps({"events": [_event("a")]}).encode())
    assert status == 202
    assert during == [False]
    assert ErrorEvent.objects.get().sentry_event_id == "sentry-1"
    assert Issue.objects.get().sentry_event_id == "sentry-1"


def test_the_ledger_row_and_the_event_commit_together(wire, monkeypatch):
    """A store that fails after the claim leaves no ledger key behind, so
    the retry is stored, not answered as a duplicate."""
    from stapel_alerts.models import ReceivedEvent

    real = ErrorEvent.objects.create
    fail = {"left": 1}

    def _create(**kwargs):
        if fail["left"]:
            fail["left"] -= 1
            raise RuntimeError("disk full")
        return real(**kwargs)

    monkeypatch.setattr(ErrorEvent.objects, "create", _create)
    event = _event("once")
    status, content = wire.post(json.dumps({"events": [event]}).encode())
    assert status == 422, content
    assert ReceivedEvent.objects.count() == 0
    status, content = wire.post(json.dumps({"events": [event]}).encode())
    assert status == 202 and json.loads(content)["accepted"] == 1


@pytest.mark.postgres
@pytest.mark.parametrize("atomic", [False, True], ids=["atomic-off", "atomic-on"])
def test_opposite_order_batches_over_two_issues_neither_deadlock_nor_wait(wire, settings, atomic):
    """Two workers, 60-event batches over two issues in opposite order, ten
    rounds: every event stored, none named for retry, no lock waited for as
    long as the reporter's TIMEOUT_SECONDS.

    The wait is bounded in the database, not by a wall clock: every request's
    connection runs with ``lock_timeout`` at TIMEOUT_SECONDS, so a deadlock
    (``deadlock_timeout``, 1 s) or a lock held for a batch fails its event
    into ``retry_events``, while a slow machine only makes requests slower."""
    from django.db.backends.signals import connection_created

    from stapel_alerts.conf import alerts_settings

    bound_ms = int(float(alerts_settings.TIMEOUT_SECONDS) * 1000)

    def _bound_lock_waits(sender, connection, **kwargs):
        with connection.cursor() as cursor:
            cursor.execute(f"SET lock_timeout = {bound_ms}")

    for conn in connections.all():
        conn.settings_dict["ATOMIC_REQUESTS"] = atomic
    connection_created.connect(_bound_lock_waits)
    try:
        wire.post(json.dumps({"events": [_event("alpha"), _event("beta")]}).encode())
        sent, retries = 2, 0
        for _ in range(10):
            a = [_event("alpha") for _ in range(30)] + [_event("beta") for _ in range(30)]
            b = [_event("beta") for _ in range(30)] + [_event("alpha") for _ in range(30)]
            sent += 120
            barrier = threading.Barrier(2)
            out = {}

            def run(name, events):
                try:
                    barrier.wait(5)
                    out[name] = wire.post(json.dumps({"events": events}).encode())
                finally:
                    connections.close_all()

            threads = [threading.Thread(target=run, args=(n, e)) for n, e in (("a", a), ("b", b))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            assert set(out) == {"a", "b"}
            for status, content in out.values():
                assert status == 202, content
                retries += len(json.loads(content).get("retry_events") or [])
        assert retries == 0
        assert ErrorEvent.objects.count() == sent
        assert Issue.objects.aggregate(n=Sum("count"))["n"] == sent
    finally:
        connection_created.disconnect(_bound_lock_waits)
        for conn in connections.all():
            conn.settings_dict["ATOMIC_REQUESTS"] = False

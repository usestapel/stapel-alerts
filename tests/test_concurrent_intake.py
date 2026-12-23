"""Two workers delivering the same events at the same time, on PostgreSQL.

The duplicate check is a unique index on the intake ledger, so the second
writer of one key waits for the first one's commit and then finds the key
taken. Shown twice: with real concurrency (two threads, one barrier), and
with a deterministic interleave — worker A is held inside its transaction
right after the step under test while the server is observed making worker
B wait on A's lock (``pg_stat_activity.wait_event_type = 'Lock'``).

PostgreSQL only: SQLite serialises every writer, so it cannot interleave.
"""
import json
import threading
import time
import uuid

import pytest
from django.db import connection, connections

from stapel_alerts import services
from stapel_alerts.models import ErrorEvent, Issue

from .intake_harness import wire_fixture  # noqa: F401 - fixture

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]


def _body(events) -> bytes:
    return json.dumps({"events": events}).encode()


def _events(n: int, message=lambda i: f"concurrent-{i}") -> list[dict]:
    return [{"message": message(i), "event_id": str(uuid.uuid4())} for i in range(n)]


def _in_thread(fn, results, name):
    def _run():
        try:
            results[name] = fn()
        finally:
            connections.close_all()

    thread = threading.Thread(target=_run, name=name)
    thread.start()
    return thread


def _someone_waits_on_a_lock(timeout=5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return True
        time.sleep(0.02)
    return False


def _answers(results):
    return [json.loads(content) for _, content in results.values()]


def test_two_workers_post_the_same_batch_at_once(wire):
    events = _events(100)
    barrier = threading.Barrier(2)
    results = {}

    def _deliver():
        barrier.wait(5)
        return wire.post(_body(events))

    threads = [_in_thread(_deliver, results, f"worker-{n}") for n in (1, 2)]
    for thread in threads:
        thread.join(30)

    answers = _answers(results)
    assert [status for status, _ in results.values()] == [202, 202]
    assert sum(a["accepted"] for a in answers) == 100
    assert sum(a["duplicates"] for a in answers) == 100
    assert ErrorEvent.objects.count() == 100
    assert sum(Issue.objects.values_list("count", flat=True)) == 100


def test_the_second_writer_of_a_key_waits_and_becomes_the_duplicate(wire, monkeypatch):
    real = services._claim
    held, release = threading.Event(), threading.Event()

    def _claim(source, event_id):
        claimed = real(source, event_id)
        if threading.current_thread().name == "worker-a":
            held.set()
            release.wait(10)
        return claimed

    monkeypatch.setattr(services, "_claim", _claim)
    events = _events(1)
    results = {}
    a = _in_thread(lambda: wire.post(_body(events)), results, "worker-a")
    assert held.wait(5)
    b = _in_thread(lambda: wire.post(_body(events)), results, "worker-b")
    try:
        assert _someone_waits_on_a_lock(), "worker B did not wait on A's uncommitted key"
    finally:
        release.set()
        a.join(10)
        b.join(10)

    assert json.loads(results["worker-a"][1])["accepted"] == 1
    assert json.loads(results["worker-b"][1])["duplicates"] == 1
    assert ErrorEvent.objects.count() == 1
    assert Issue.objects.get().count == 1


def test_two_events_opening_the_same_issue_at_once_are_both_counted(wire, monkeypatch):
    """Distinct events, one new fingerprint: the second create meets the
    first's uncommitted row and updates it instead of failing."""
    real = services._create_issue
    held, release = threading.Event(), threading.Event()

    def _create(**fields):
        result = real(**fields)
        if threading.current_thread().name == "worker-a":
            held.set()
            release.wait(10)
        return result

    monkeypatch.setattr(services, "_create_issue", _create)
    first, second = _events(2, message=lambda i: "one new bug")
    results = {}
    a = _in_thread(lambda: wire.post(_body([first])), results, "worker-a")
    assert held.wait(5)
    b = _in_thread(lambda: wire.post(_body([second])), results, "worker-b")
    try:
        assert _someone_waits_on_a_lock()
    finally:
        release.set()
        a.join(10)
        b.join(10)

    assert [json.loads(r[1])["accepted"] for r in results.values()] == [1, 1]
    assert ErrorEvent.objects.count() == 2
    assert Issue.objects.get().count == 2


def test_two_events_into_one_issue_at_once_add_up(wire, monkeypatch):
    """The issue row is locked for the update: B reads A's count, not the
    one from before A, so neither occurrence is overwritten."""
    wire.post(_body(_events(1, message=lambda i: "a known bug")))
    real_save = Issue.save
    held, release = threading.Event(), threading.Event()

    def _save(self, *args, **kwargs):
        if threading.current_thread().name == "worker-a" and not held.is_set():
            held.set()
            release.wait(10)
        return real_save(self, *args, **kwargs)

    monkeypatch.setattr(Issue, "save", _save)
    first, second = _events(2, message=lambda i: "a known bug")
    results = {}
    a = _in_thread(lambda: wire.post(_body([first])), results, "worker-a")
    assert held.wait(5)
    b = _in_thread(lambda: wire.post(_body([second])), results, "worker-b")
    waited = _someone_waits_on_a_lock(timeout=2.0)
    release.set()
    a.join(10)
    b.join(10)

    assert Issue.objects.get().count == 3
    assert waited

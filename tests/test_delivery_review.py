"""Edges of background delivery found in review: what is queued by reference,
what one bad event can take with it, chunking, retry state, and the guards
whose removal no other test noticed."""
import threading
import time

import pytest

import stapel_alerts
from stapel_alerts import _delivery, transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent
from stapel_alerts.serializers import MAX_BATCH


def _reporter(settings, **extra):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 100000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": "a-key",
        "FALLBACK_AFTER_MINUTES": 60,
        "NOTIFY": "none",
        "BUFFER_MAX": 1000,
        **extra,
    }


def _events(n, prefix="e"):
    return [{"message": f"{prefix}-{i}", "service": "svc-billing"} for i in range(n)]


# ── What the caller hands over is copied, not referenced ────────────────


def test_a_context_mutated_after_capture_is_stored_as_it_was(settings, monkeypatch):
    _reporter(settings)
    gate = threading.Event()
    posted = []

    def _post(batch):
        gate.wait(5)
        posted.extend(batch)
        return True

    monkeypatch.setattr(transport, "_post", _post)
    context = {"order": {"id": 7, "lines": [1, 2]}, "state": "charging"}

    assert capture("charge failed", context=context) is True
    # The caller keeps using its dict after capture() returned.
    context["state"] = "refunded"
    context["order"]["lines"].append(3)
    context["later"] = True
    gate.set()

    assert stapel_alerts.flush(2) is True
    assert posted[0]["context"] == {"order": {"id": 7, "lines": [1, 2]}, "state": "charging"}


def test_an_unknown_object_in_the_context_travels_as_its_type_name(settings, monkeypatch):
    """Not its repr: a repr can carry a secret no key name points at."""
    _reporter(settings)
    posted = []
    monkeypatch.setattr(transport, "_post", lambda batch: posted.extend(batch) or True)

    class _Opaque:
        def __repr__(self):
            return "<Opaque 42>"

    assert capture("odd context", context={"thing": _Opaque(), "n": 1}) is True
    assert stapel_alerts.flush(2) is True
    assert posted[0]["context"] == {"thing": "<_Opaque>", "n": 1}


# ── One bad event does not take the buffer with it ──────────────────────


def test_an_unserialisable_event_does_not_lose_the_rest(settings, monkeypatch):
    """_post never raises: a payload json cannot encode is sanitised, and
    the events drained with it are still delivered."""
    _reporter(settings)
    bodies = []

    class _Response:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _urlopen(request, timeout=None):
        import json

        bodies.append(json.loads(request.data))
        return _Response()

    monkeypatch.setattr(transport.urllib.request, "urlopen", _urlopen)
    bad = {"message": "bad", "trace": "t" * 50_000, "context": {"lock": threading.Lock()}}

    assert transport.deliver([*_events(2), bad], respect_backoff=False) is True

    sent = [event["message"] for body in bodies for event in body["events"]]
    assert sent == ["e-0", "e-1", "bad"]
    assert isinstance(bodies[0]["events"][2]["context"]["lock"], str)
    assert bodies[0]["events"][2]["trace"] == "t" * 50_000
    assert len(transport.buffer) == 0


# ── Chunking to the receiver's MAX_BATCH ────────────────────────────────


def test_a_large_backlog_goes_up_in_chunks_the_receiver_accepts(settings, monkeypatch):
    _reporter(settings, RETRY_BACKOFF=[])
    sizes = []
    monkeypatch.setattr(transport, "_post", lambda batch: sizes.append(len(batch)) or True)
    n = MAX_BATCH * 2 + 50

    assert transport.deliver(_events(n), respect_backoff=False) is True

    assert sizes == [MAX_BATCH, MAX_BATCH, 50]
    assert max(sizes) <= MAX_BATCH


def test_a_failed_chunk_rebuffers_only_what_was_not_delivered(settings, monkeypatch):
    _reporter(settings, RETRY_BACKOFF=[])
    seen = []
    outcomes = iter([True, False])

    def _post(batch):
        seen.append([e["message"] for e in batch])
        return next(outcomes)

    monkeypatch.setattr(transport, "_post", _post)
    n = MAX_BATCH + 30

    assert transport.deliver(_events(n), respect_backoff=False) is False
    # The first chunk was accepted; only the failed one is held.
    held = [e["message"] for e in transport.buffer.peek()]
    assert held == [f"e-{i}" for i in range(MAX_BATCH, n)]

    retried = []
    monkeypatch.setattr(transport, "_post", lambda batch: retried.extend(batch) or True)
    assert transport.deliver([], respect_backoff=False) is True
    delivered = seen[0] + [e["message"] for e in retried]
    assert delivered == [f"e-{i}" for i in range(n)]  # each once, in order


# ── Retry state ─────────────────────────────────────────────────────────


def test_a_success_starts_the_schedule_over(settings, monkeypatch):
    _reporter(settings, RETRY_BACKOFF=[1, 5, 30])
    clock = [1000.0]
    monkeypatch.setattr(_delivery, "_clock", lambda: clock[0])
    results = iter([False, True, False])
    monkeypatch.setattr(transport, "_post", lambda batch: next(results))

    transport.deliver(_events(1, "a"), respect_backoff=False)
    assert transport.buffer.next_attempt_at == 1001.0
    clock[0] = 1002.0
    assert transport.deliver(_events(1, "b"), respect_backoff=False) is True
    assert transport.buffer.failures == 0 and transport.buffer.next_attempt_at == 0.0

    # The next outage starts from the first step, not from where the last
    # one stopped.
    transport.deliver(_events(1, "c"), respect_backoff=False)
    assert transport.buffer.next_attempt_at == 1003.0


# ── flush tells the truth about the owner's store ───────────────────────


@pytest.mark.django_db
def test_flush_is_false_when_the_owner_store_failed(settings, monkeypatch):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    from stapel_alerts import services

    def _broken(**kwargs):
        raise RuntimeError("the database is gone")

    real = services.record
    monkeypatch.setattr(services, "record", _broken)

    assert capture("not stored") is True
    # The worker finishes the failed batch BEFORE flush() is called, and
    # flush must still say no.
    assert _delivery.wait_idle(2) is True
    assert stapel_alerts.flush(2) is False
    # The event is held, as a reporter holds it: still no.
    assert stapel_alerts.flush(2) is False
    assert len(transport.buffer) == 1
    monkeypatch.setattr(services, "record", real)
    assert stapel_alerts.flush(2) is True
    assert ErrorEvent.objects.get().message == "not stored"


@pytest.mark.django_db
def test_flush_called_while_the_failing_batch_runs_is_false(settings, monkeypatch):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    from stapel_alerts import services

    entered = threading.Event()
    release = threading.Event()

    def _broken(**kwargs):
        entered.set()
        release.wait(5)
        raise RuntimeError("the database is gone")

    monkeypatch.setattr(services, "record", _broken)

    assert capture("not stored") is True
    assert entered.wait(2)
    threading.Timer(0.05, release.set).start()
    assert stapel_alerts.flush(2) is False


@pytest.mark.django_db
def test_the_worker_refreshes_its_connection_before_each_owner_batch(settings, monkeypatch):
    """close_old_connections() before the store, in the worker thread: a
    connection past CONN_MAX_AGE or broken by an error is not reused."""
    import django.db

    from stapel_alerts import services

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    calls = []
    real_close = django.db.close_old_connections
    real_record = services.record

    def _close(**kwargs):
        calls.append(("close_old_connections", threading.get_ident()))
        return real_close(**kwargs)

    def _record(**kwargs):
        calls.append(("record", threading.get_ident()))
        return real_record(**kwargs)

    monkeypatch.setattr(django.db, "close_old_connections", _close)
    monkeypatch.setattr(services, "record", _record)

    assert capture("stored") is True
    assert stapel_alerts.flush(2) is True

    first_record = next(i for i, c in enumerate(calls) if c[0] == "record")
    worker = calls[first_record][1]
    assert worker != threading.get_ident()
    assert ("close_old_connections", worker) in calls[:first_record]


# ── The late fork repair is serialised ──────────────────────────────────


def test_two_threads_repairing_a_stale_state_lose_no_event(settings, monkeypatch):
    """A child whose at-fork hook did not run: the first two threads to
    capture both see the parent's state. One repair, one state, both kept."""
    _reporter(settings)
    posted = []
    monkeypatch.setattr(transport, "_post", lambda batch: posted.extend(batch) or True)

    assert capture("warm up") is True
    assert stapel_alerts.flush(2) is True
    stale = _delivery._state
    stale.pid = -1  # what a child sees when the hook did not run
    real_repair = _delivery._after_fork_in_child
    repairs = []

    def _slow_repair():
        repairs.append(threading.get_ident())
        time.sleep(0.05)
        real_repair()

    monkeypatch.setattr(_delivery, "_after_fork_in_child", _slow_repair)
    barrier = threading.Barrier(2)
    results = {}

    def _capture(name):
        barrier.wait()
        results[name] = capture(name)

    threads = [threading.Thread(target=_capture, args=(n,)) for n in ("left", "right")]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert results == {"left": True, "right": True}
        # One repair: a second one would drop the first thread's fresh
        # state (its queue then invisible to flush() and to the exit flush).
        assert len(repairs) == 1
        assert stapel_alerts.flush(2) is True
        assert {e["message"] for e in posted} >= {"left", "right"}
    finally:
        with stale.cv:
            stale.stop.set()
            stale.cv.notify_all()


# ── The self-report notice reads the receiver's mode ────────────────────


@pytest.mark.django_db
def test_a_correctly_configured_owner_is_not_told_it_posts_to_itself(
    settings, staff_client, monkeypatch, caplog
):
    """An owner's web and celery processes share a SERVICE name, and the
    celery one may legitimately report over HTTP. A receiver that resolves
    as the owner has nothing to say about that — and stores the events."""
    import logging

    from stapel_alerts import views
    from stapel_alerts.models import ErrorEvent

    settings.STAPEL_ALERTS = {"SERVICE": "svc-alerts", "MODE": "owner"}
    monkeypatch.setattr(views, "_own_report_noticed", False)
    body = {"events": [{"message": "from my celery", "service": "svc-alerts"}]}

    with caplog.at_level(logging.WARNING, logger="stapel_alerts.views"):
        response = staff_client.post("/alerts/api/v1/report", body, format="json")

    assert response.status_code == 202
    assert not [r for r in caplog.records if "its own service name" in r.getMessage()]
    assert ErrorEvent.objects.filter(message="from my celery").count() == 1


@pytest.mark.django_db
def test_an_alert_raised_in_a_transaction_that_rolls_back_is_kept(settings):
    """The behaviour change owner mode documents: the store is written on the
    worker's connection, outside the caller's transaction."""
    from django.db import transaction

    from stapel_alerts.models import ErrorEvent

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}

    class _Rollback(Exception):
        pass

    with pytest.raises(_Rollback):
        with transaction.atomic():
            assert capture("raised inside a failing transaction") is True
            raise _Rollback

    assert stapel_alerts.flush(2) is True
    assert ErrorEvent.objects.filter(message="raised inside a failing transaction").count() == 1


# ── Interpreter shutdown, reporter-mode connections ─────────────────────


def test_a_capture_when_no_thread_can_start_is_delivered_inline(settings, monkeypatch):
    """At interpreter shutdown (3.12+) Thread.start() raises RuntimeError;
    the first capture then must not sit in a queue nobody will drain."""
    _reporter(settings)
    posted = []
    monkeypatch.setattr(transport, "_post", lambda batch: posted.extend(batch) or True)

    def _no_threads(self):
        raise RuntimeError("can't create new thread at interpreter shutdown")

    monkeypatch.setattr(threading.Thread, "start", _no_threads)

    assert capture("said while shutting down") is True
    assert [e["message"] for e in posted] == ["said while shutting down"]
    assert _delivery.queued() == 0


def test_the_reporter_worker_closes_connections_when_idle(settings, monkeypatch):
    """A reporter's worker can open a database connection too (a NOTIFY
    fallback through a channel that reads settings from the database); it
    gives it back when idle, as the owner's does."""
    import django.db

    _reporter(settings)
    senders = []
    monkeypatch.setattr(transport, "_post", lambda batch: senders.append(threading.get_ident()) or True)
    closed = []
    real_close_all = django.db.connections.close_all

    def _close_all():
        closed.append(threading.get_ident())
        return real_close_all()

    monkeypatch.setattr(django.db.connections, "close_all", _close_all)

    assert capture("reported") is True
    assert stapel_alerts.flush(2) is True
    assert senders and senders[0] != threading.get_ident()
    assert senders[0] in closed

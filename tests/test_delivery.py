"""Background delivery: capture() hands off, one worker per process delivers.

The defect these guard: delivery used to run in the caller's thread, and a
reporter whose owner refused connections slept through the whole backoff
schedule (1 + 5 + 30 s) inside every capture() — so every failure a fleet
logged during an owner outage stalled the code that logged it.
"""
import logging
import os
import sys
import threading
import time

import pytest

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture, reset_rate_limit


def _reporter(settings, **extra):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 1000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": "a-key",
        "FALLBACK_AFTER_MINUTES": 60,
        "NOTIFY": "none",
        **extra,
    }


def _delivery():
    from stapel_alerts import _delivery

    return _delivery


class _GatedPost:
    """A fake ``_post`` that blocks until the test opens the gate."""

    def __init__(self, result=True):
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.result = result
        self.calls = []  # (thread ident, batch)

    def __call__(self, batch):
        self.calls.append((threading.get_ident(), list(batch)))
        self.entered.set()
        self.gate.wait(10)
        return self.result


def _capture_in_thread(*args, **kwargs):
    """Run capture() in a helper thread; return (thread, result holder)."""
    result = {}

    def _target():
        started = time.monotonic()
        result["accepted"] = capture(*args, **kwargs)
        result["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread, result


# ── The caller is never blocked ─────────────────────────────────────────


def test_capture_returns_while_the_owner_is_still_hanging(settings, monkeypatch):
    _reporter(settings)
    post = _GatedPost()
    monkeypatch.setattr(transport, "_post", post)

    thread, result = _capture_in_thread("owner hangs", level="error")
    thread.join(0.5)
    try:
        assert not thread.is_alive(), "capture() blocked on delivery"
        assert result["accepted"] is True
        assert result["elapsed"] < 0.5
    finally:
        post.gate.set()
        thread.join(5)

    assert stapel_alerts.flush(timeout=2) is True
    assert len(post.calls) == 1
    sender, batch = post.calls[0]
    assert batch[0]["message"] == "owner hangs"
    assert sender != thread.ident and sender != threading.get_ident()


def test_flush_gives_up_at_its_deadline(settings, monkeypatch):
    _reporter(settings)
    post = _GatedPost()
    monkeypatch.setattr(transport, "_post", post)
    try:
        assert capture("stuck") is True
        assert post.entered.wait(2)

        started = time.monotonic()
        assert stapel_alerts.flush(timeout=0.1) is False
        assert time.monotonic() - started < 0.5
    finally:
        post.gate.set()


# ── Backoff is state, not a sleep per batch ─────────────────────────────


class _FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_an_unreachable_owner_is_knocked_on_by_the_schedule_not_per_capture(
    settings, monkeypatch
):
    _reporter(settings, RETRY_BACKOFF=[1, 5, 30])
    delivery = _delivery()
    clock = _FakeClock()
    monkeypatch.setattr(delivery, "_clock", clock)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    attempts = []

    def _refused(batch):
        attempts.append(len(batch))
        return False

    monkeypatch.setattr(transport, "_post", _refused)

    def _settle():
        assert delivery.wait_idle(2) is True

    capture("first")
    _settle()
    assert attempts == [1]

    # Fifty more failures inside the 1 s window: accumulated, not sent.
    for i in range(50):
        capture(f"inside the window {i}")
    _settle()
    delivery.wake()
    _settle()
    assert attempts == [1]

    # The clock passes the first step: ONE attempt carrying everything.
    clock.now += 1.01
    delivery.wake()
    _wait_for(lambda: len(attempts) == 2)
    _settle()
    assert attempts == [1, 51]

    # The next step is 5 s: 4 s later nothing, past it one more.
    clock.now += 4
    delivery.wake()
    _settle()
    assert len(attempts) == 2
    clock.now += 1.01
    delivery.wake()
    _wait_for(lambda: len(attempts) == 3)
    assert len(attempts) == 3


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not reached")


def test_the_sync_switch_does_not_sleep_through_the_schedule_either(settings, monkeypatch):
    _reporter(settings, DELIVERY="sync", RETRY_BACKOFF=[1, 5, 30])
    attempts = []
    monkeypatch.setattr(transport, "_post", lambda batch: attempts.append(threading.get_ident()) or False)

    started = time.monotonic()
    for i in range(5):
        assert capture(f"sync {i}") is True
    assert time.monotonic() - started < 0.5

    # In the caller's thread, once; the other four landed inside the window.
    assert attempts == [threading.get_ident()]
    assert len(transport.buffer) == 5


def test_a_sync_reporter_keeps_what_one_capture_did_not_attempt(settings, monkeypatch):
    """More than ``SYNC_MAX_EVENTS`` held: one capture sends that many, the
    rest stay held for the next ones, none is lost or sent twice."""
    import uuid

    _reporter(settings, DELIVERY="sync", RETRY_BACKOFF=[], BUFFER_MAX=500)
    posted = []
    monkeypatch.setattr(transport, "_post", lambda batch: posted.extend(e["message"] for e in batch) or True)
    held = [f"held-{i}" for i in range(30)]
    transport.hold([transport.wire_event({"event_id": str(uuid.uuid4()), "message": m}) for m in held])

    assert capture("new") is True
    assert len(posted) == transport.SYNC_MAX_EVENTS and "new" in posted
    assert len(transport.buffer) == 31 - transport.SYNC_MAX_EVENTS
    for i in range(3):
        assert capture(f"next-{i}") is True
    assert len(transport.buffer) == 0
    assert sorted(posted) == sorted(held + ["new"] + [f"next-{i}" for i in range(3)])


def test_a_sync_capture_does_not_wait_for_another_threads_post(settings, monkeypatch):
    """The worker is mid-POST to an owner that takes its time: a sync
    capture in a request thread holds its event and returns."""
    _reporter(settings, RETRY_BACKOFF=[])
    post = _GatedPost()
    monkeypatch.setattr(transport, "_post", post)
    assert capture("by the worker") is True
    assert post.entered.wait(5)
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "DELIVERY": "sync"}
    try:
        started = time.monotonic()
        assert capture("in a request") is True
        took = time.monotonic() - started
    finally:
        post.gate.set()
    assert took < 0.5
    assert stapel_alerts.flush(5) is True
    sent = [e["message"] for _, batch in post.calls for e in batch]
    assert sorted(sent) == ["by the worker", "in a request"]


# ── Overflow drops the new item, once loudly ────────────────────────────


def test_a_full_queue_drops_the_new_event_and_warns_once(settings, monkeypatch, caplog):
    _reporter(settings, QUEUE_MAX=2)
    post = _GatedPost()
    monkeypatch.setattr(transport, "_post", post)
    counted = []
    from stapel_core.observability import metrics

    real_counter = metrics.counter

    def _counter(name, value=1.0, labels=None, **kwargs):
        if name == "alerts_dropped_total":
            counted.append((value, dict(labels or {})))
        return real_counter(name, value, labels, **kwargs)

    monkeypatch.setattr(metrics, "counter", _counter)
    delivery = _delivery()

    try:
        assert capture("taken by the worker") is True
        assert post.entered.wait(2)  # the worker is stuck inside this one
        assert capture("queued 1") is True
        assert capture("queued 2") is True

        with caplog.at_level(logging.WARNING, logger="stapel_alerts"):
            thread, result = _capture_in_thread("one too many")
            thread.join(0.5)
            assert not thread.is_alive()
            assert result["accepted"] is False
            assert counted == [(1.0, {"reason": "queue_full"})]
            assert transport.buffer.dropped == 1
            # A second drop inside the throttle window: counted, not logged.
            assert capture("two too many") is False
        warnings = [r for r in caplog.records if "delivery queue full" in r.getMessage()]
        assert len(warnings) == 1
        assert len(counted) == 2 and transport.buffer.dropped == 2
        assert delivery.queued() == 2
    finally:
        post.gate.set()

    assert stapel_alerts.flush(2) is True
    delivered = [item["message"] for _, batch in post.calls for item in batch]
    # The old ones were kept, the new ones dropped.
    assert delivered == ["taken by the worker", "queued 1", "queued 2"]


# ── No recursion ────────────────────────────────────────────────────────


def test_an_error_logged_inside_the_worker_enqueues_nothing(settings, monkeypatch):
    _reporter(settings)
    delivery = _delivery()
    posted = []

    def _post_that_logs(batch):
        posted.append(list(batch))
        # Something on the delivery path logs at ERROR, from a non-excluded
        # logger. The root handler sees it — and must not file it.
        logging.getLogger("some.host.module").error("proxy said no")
        return True

    monkeypatch.setattr(transport, "_post", _post_that_logs)

    assert capture("the original") is True
    assert stapel_alerts.flush(2) is True
    assert delivery.queued() == 0
    assert stapel_alerts.flush(2) is True
    assert [item["message"] for batch in posted for item in batch] == ["the original"]


# ── Fork safety ─────────────────────────────────────────────────────────


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
# Forking a multi-threaded process is the scenario under test.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_forked_child_gets_its_own_queue_and_worker_and_delivers(settings, monkeypatch):
    """Forked while the parent's worker is inside a delivery, holding the
    transport's lock, with a backlog. The child must deliver its own event —
    not deadlock on the inherited lock, not re-send the parent's backlog."""
    _reporter(settings)
    post = _GatedPost()
    monkeypatch.setattr(transport, "_post", post)
    delivery = _delivery()

    assert capture("parent, in flight") is True
    assert post.entered.wait(2)
    assert capture("parent, queued") is True
    parent_state = delivery._state

    read_fd, write_fd = os.pipe()
    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        code = 1
        try:
            os.close(read_fd)
            child_calls = []

            def _child_post(batch):
                child_calls.append([item["message"] for item in batch])
                return True

            transport._post = _child_post
            ok = capture("child event") and stapel_alerts.flush(2)
            state = delivery._state
            report = repr((
                bool(ok),
                state is not parent_state,
                state.pid == os.getpid(),
                state.thread is not parent_state.thread,
                child_calls,
            ))
            os.write(write_fd, report.encode())
            code = 0
        finally:
            os._exit(code)

    os.close(write_fd)
    try:
        _, status = os.waitpid(pid, 0)
        with os.fdopen(read_fd) as pipe:
            report = pipe.read()
    finally:
        post.gate.set()
    assert os.waitstatus_to_exitcode(status) == 0, report
    assert report == repr((True, True, True, True, [["child event"]]))

    # The parent is untouched by its child: its backlog is still its own.
    assert stapel_alerts.flush(2) is True
    delivered = [item["message"] for _, batch in post.calls for item in batch]
    assert delivered == ["parent, in flight", "parent, queued"]


# ── Short-lived processes ───────────────────────────────────────────────


def test_a_short_lived_process_flushes_at_exit(tmp_path):
    """A management command captures and exits; atexit delivers the queue."""
    import subprocess

    out = tmp_path / "posted.txt"
    script = f"""
import django
from django.conf import settings
from stapel_alerts._codegen_settings import settings_kwargs
kwargs = settings_kwargs()
kwargs["STAPEL_ALERTS"] = {{
    "SERVICE": "svc-cron", "OWNER_URL": "https://owner.example.com",
    "SERVICE_KEY": "k", "NOTIFY": "none",
}}
settings.configure(**kwargs)
django.setup()
from stapel_alerts import transport, capture

def _post(batch):
    with open({str(out)!r}, "a") as fh:
        for item in batch:
            fh.write(item["message"] + "\\n")
    return True

transport._post = _post
assert capture("from a cron job") is True
"""
    root = os.path.dirname(os.path.dirname(stapel_alerts.__file__))
    env = {**os.environ, "PYTHONPATH": root + os.pathsep + os.environ.get("PYTHONPATH", "")}
    done = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert out.read_text() == "from a cron job\n"


def test_a_celery_child_flushes_on_worker_process_shutdown(settings, monkeypatch):
    from stapel_alerts import inputs

    _reporter(settings, FLUSH_ON_EXIT_SECONDS=1.5)
    asked = []
    monkeypatch.setattr(_delivery(), "flush", lambda timeout: asked.append(timeout) or True)

    inputs.flush_on_worker_shutdown(sender=None, pid=123, exitcode=0)

    assert asked == [1.5]


# ── What travels ────────────────────────────────────────────────────────


def test_an_event_carries_the_time_it_happened_not_the_time_it_arrived(settings, monkeypatch):
    from datetime import datetime, timezone

    _reporter(settings)
    posted = []
    monkeypatch.setattr(transport, "_post", lambda batch: posted.extend(batch) or True)
    before = datetime.now(timezone.utc)

    capture("timestamped")
    assert stapel_alerts.flush(2) is True

    occurred = datetime.fromisoformat(posted[0]["occurred_at"])
    assert before <= occurred <= datetime.now(timezone.utc)


def test_flush_with_nothing_captured_is_true_at_once():
    reset_rate_limit()
    started = time.monotonic()
    assert stapel_alerts.flush(timeout=1) is True
    assert time.monotonic() - started < 0.1

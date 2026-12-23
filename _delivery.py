"""Background delivery: ``capture()`` hands off, one worker thread delivers.

``capture()`` runs on a caller's failure path — a request handler, a Celery
task, a management command — and must cost that caller nothing it can feel.
So it only appends the payload to a bounded in-memory queue and returns. One
daemon thread per process takes what is queued and hands it to the transport:
the local store in owner mode, the owner's HTTP endpoint in reporter mode.

Properties this module is responsible for:

* **The caller is never blocked.** The hand-off is an append under a lock
  held for a few instructions; no I/O, no sleep, no wait on the worker.
* **Backoff is state, not a sleep.** After a failed report the transport
  records "no attempt before T"; until then the worker only accumulates. An
  unreachable owner costs one attempt per backoff step, however many
  captures happen meanwhile. Every wait is on a condition that ``stop()`` and
  ``flush()`` notify, so shutdown never sits out a backoff.
* **Overflow drops the new item and keeps the old ones**, counts it in the
  same ``dropped`` figure the fallback digest reports and in the
  ``alerts_dropped_total`` metric, and logs one throttled WARNING on this
  package's own logger (which the capture handler excludes).
* **Fork safety.** The queue, its condition, the worker and the transport's
  retry state are recreated in a forked child (``os.register_at_fork``, and a
  pid check on the state as a second line), so a child never inherits a lock
  held by its parent's worker or re-sends its parent's backlog.
* **Short-lived processes** flush at exit with a bounded deadline
  (``FLUSH_ON_EXIT_SECONDS``, one attempt, no backoff); Celery prefork
  children do the same on ``worker_process_shutdown`` (see ``inputs``).
* **No recursion.** The worker thread runs with ``capture()``'s re-entrancy
  flag raised, so an ERROR logged while delivering enqueues nothing.

What is lost: whatever is still queued when the process dies without running
its exit hooks (SIGKILL, OOM kill, ``os._exit``), or when the exit flush runs
out of its deadline. ``DELIVERY = "sync"`` returns to delivering in the
caller's thread; it is an emergency switch, not a test seam — tests call
:func:`flush`.
"""
from __future__ import annotations

import atexit
import logging
import os
import threading
import time
from collections import deque

logger = logging.getLogger(__name__)

DROPPED_METRIC = "alerts_dropped_total"
_DROPPED_DESCRIPTION = "Alert events dropped before reaching the store"

#: Seconds between two overflow WARNINGs. The count in between is carried.
DROP_WARNING_INTERVAL = 60.0

#: The worker's clock. A module attribute so a test can freeze time instead
#: of sleeping through a backoff schedule.
_clock = time.monotonic


class _State:
    """Everything one process needs to hand off and deliver.

    Created lazily, once per process; a forked child gets a new one.
    """

    def __init__(self, maxsize: int) -> None:
        self.pid = os.getpid()
        self.maxsize = max(1, maxsize)
        self.cv = threading.Condition()
        self.items: deque = deque()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        #: True while the worker is delivering a batch it took off the queue.
        self.busy = False
        #: A flush asked for one attempt now, whatever the backoff says.
        self.force = False
        #: Completed delivery cycles; flush waits for one to finish.
        self.cycles = 0
        #: Cycles whose delivery did not reach a store.
        self.failed_cycles = 0
        #: ``failed_cycles`` as of the last flush() that reported on it.
        self.failed_reported = 0
        self.last_drop_warning: float | None = None
        self.drops_since_warning = 0


_state: _State | None = None
#: pid -> the lock that creates or repairs this process's state. Keyed by
#: pid so a child never waits on a lock a parent thread held at the fork,
#: even when the at-fork hook did not run; ``setdefault`` hands every thread
#: of one process the same lock.
_state_locks: dict[int, threading.Lock] = {}


def _state_lock() -> threading.Lock:
    pid = os.getpid()
    lock = _state_locks.get(pid)
    if lock is None:
        lock = _state_locks.setdefault(pid, threading.Lock())
    return lock
_atexit_registered = False


def _settings():
    from .conf import alerts_settings

    return alerts_settings


def _get_state() -> _State:
    global _state
    pid = os.getpid()
    state = _state
    if state is not None and state.pid == pid:
        return state
    with _state_lock():
        if _state is not None and _state.pid != pid:
            # A fork the at-fork hook did not see. Same repair, done late,
            # once: every other thread waits here and then finds it done.
            _after_fork_in_child()
        if _state is None:
            _state = _State(int(_settings().QUEUE_MAX))
        return _state


def _ensure_worker(state: _State) -> bool:
    """Start the worker if it is not running; False when no thread can start
    (interpreter shutdown). Caller holds ``state.cv``."""
    global _atexit_registered
    if state.thread is not None and state.thread.is_alive():
        return True
    if state.stop.is_set():
        return False
    thread = threading.Thread(
        target=_run, args=(state,), name="stapel-alerts-delivery", daemon=True
    )
    try:
        thread.start()
    except RuntimeError:
        # "can't create new thread at interpreter shutdown" (3.12+).
        state.thread = None
        return False
    state.thread = thread
    if not _atexit_registered:
        _atexit_registered = True
        atexit.register(_flush_at_exit)
    return True


def enqueue(payload: dict) -> bool:
    """Hand one payload to the worker. Never blocks. False = dropped."""
    state = _get_state()
    with state.cv:
        if len(state.items) >= state.maxsize:
            accepted = False
            warn = _note_drop(state)
        else:
            state.items.append(payload)
            state.cv.notify_all()
            accepted = True
            warn = None
        inline = []
        if not _ensure_worker(state) and accepted and not state.busy:
            # No worker can run (interpreter shutdown): nobody would drain
            # the queue, so what is in it goes now, in this thread, once.
            inline = list(state.items)
            state.items.clear()
    if inline:
        from .transport import deliver

        deliver(inline, respect_backoff=False, force=True)
    if not accepted:
        record_dropped("queue_full", 1)
        if warn is not None:
            logger.warning(
                "alerts: delivery queue full (%d); dropped %d new event(s) since "
                "the last warning, keeping the older ones",
                state.maxsize,
                warn,
            )
    return accepted


def _note_drop(state: _State) -> int | None:
    """Count a drop; return the number to warn about, or None to stay quiet."""
    state.drops_since_warning += 1
    now = time.monotonic()
    if (
        state.last_drop_warning is not None
        and now - state.last_drop_warning < DROP_WARNING_INTERVAL
    ):
        return None
    state.last_drop_warning = now
    count = state.drops_since_warning
    state.drops_since_warning = 0
    return count


def record_dropped(reason: str, count: int) -> None:
    """Fold *count* drops into the transport's figure and the metric."""
    if count <= 0:
        return
    from .transport import buffer

    if reason != "buffer_full":
        # buffer_full drops are counted by the buffer itself.
        buffer.count_dropped(count)
    try:
        from stapel_core.observability import metrics

        metrics.counter(
            DROPPED_METRIC,
            float(count),
            labels={"reason": reason},
            description=_DROPPED_DESCRIPTION,
        )
    except Exception:  # pragma: no cover - the facade guards itself
        logger.debug("alerts: dropped metric not recorded", exc_info=True)


def _run(state: _State) -> None:
    from ._capture import _reentrant

    # Anything this thread logs while delivering must not be captured: it
    # would enqueue an alert about failing to deliver alerts, forever.
    _reentrant.busy = True
    try:
        _loop(state)
    finally:
        _close_connections()


def _loop(state: _State) -> None:
    from .transport import buffer, retry_timer_armed

    while True:
        with state.cv:
            while True:
                if state.stop.is_set():
                    return
                now = _clock()
                if state.items:
                    pending = True
                else:
                    # Only what this worker may attempt: not events in a
                    # caller's open transaction or another thread's attempt.
                    pending = buffer.held_count() > 0 and (state.force or retry_timer_armed())
                due = state.force or now >= buffer.next_attempt_at
                if pending and due:
                    attempt = True
                    break
                if state.items:
                    # Inside a backoff window: move them to the outage
                    # buffer and keep waiting, so the hand-off queue stays
                    # free for callers.
                    attempt = False
                    break
                if state.force and not pending:
                    # A flush with nothing to do: complete its cycle.
                    state.force = False
                    state.cycles += 1
                    state.cv.notify_all()
                    continue
                if pending:
                    state.cv.wait(max(buffer.next_attempt_at - now, 0.0))
                else:
                    state.cv.wait()
            incoming = list(state.items)
            state.items.clear()
            forced = attempt and state.force
            if attempt:
                state.force = False
            state.busy = True
        if not attempt:
            try:
                from .transport import hold

                hold(incoming)
            except Exception:
                logger.warning("alerts: holding events failed", exc_info=True)
            finally:
                with state.cv:
                    state.busy = False
                    state.cv.notify_all()
            continue
        ok = False
        try:
            ok = _deliver(state, incoming, forced)
        except Exception:
            logger.warning("alerts: delivery failed", exc_info=True)
        finally:
            with state.cv:
                state.busy = False
                state.cycles += 1
                if not ok:
                    state.failed_cycles += 1
                state.cv.notify_all()


def _deliver(state: _State, incoming: list[dict], forced: bool = False) -> bool:
    from .transport import deliver

    from django.db import close_old_connections

    # This thread's connection outlives any request: CONN_MAX_AGE between
    # batches, and given back as soon as the queue is empty, so an idle
    # worker holds no backend however long the process lives. A reporter's
    # worker gets the same treatment: the NOTIFY fallback may open one.
    close_old_connections()
    try:
        return deliver(incoming, respect_backoff=False, force=forced)
    finally:
        with state.cv:
            idle = not state.items
        if idle:
            _close_connections()
        else:
            close_old_connections()


def _close_connections() -> None:
    """Close this thread's database connections, if it opened any."""
    try:
        from django.db import connections

        connections.close_all()
    except Exception:
        logger.debug("alerts: closing the worker's connections failed", exc_info=True)


def flush(timeout: float = 2.0) -> bool:
    """Deliver what is queued now; wait at most *timeout* seconds.

    Makes one attempt immediately, even inside a backoff window. Returns True
    when nothing is left queued or held for retry AND no delivery has failed
    since the previous flush() that returned (or since the process started).
    False on timeout, or when anything failed in that span — including a
    batch the worker had already finished, failed, before this call. A
    failure is reported by one flush(); a reporter keeps failed events held
    and retries them on schedule, so its next flush() says False again while
    they are held.

    For tests and short-lived processes. In owner mode the worker writes on
    its own database connection, so a test asserting rows after ``flush()``
    needs a transactional test (``django_db(transaction=True)``).
    """
    from .transport import buffer

    state = _state
    if state is None or state.pid != os.getpid():
        return len(buffer) == 0
    deadline = time.monotonic() + max(timeout, 0.0)
    with state.cv:
        if not state.items and not state.busy and len(buffer) == 0:
            return _report_failures(state)
        if not _ensure_worker(state):
            return False
        start = state.cycles
        state.force = True
        state.cv.notify_all()
        try:
            while state.busy or state.items or state.cycles == start:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                state.cv.wait(remaining)
        finally:
            # A forced attempt the worker never got to is not owed later.
            state.force = False
        ok = _report_failures(state)
    return ok and len(buffer) == 0


def _report_failures(state: _State) -> bool:
    """True when no cycle failed since the last report. Caller holds cv."""
    ok = state.failed_cycles == state.failed_reported
    state.failed_reported = state.failed_cycles
    return ok


def wait_idle(timeout: float = 2.0) -> bool:
    """Wait until the queue is empty and the worker is not delivering.

    Unlike :func:`flush` it forces no attempt, so a test can count attempts
    and digests exactly. True when idle within *timeout*.
    """
    state = _state
    if state is None or state.pid != os.getpid():
        return True
    deadline = time.monotonic() + max(timeout, 0.0)
    with state.cv:
        while state.busy or state.items:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            state.cv.wait(remaining)
    return True


def wake() -> None:
    """Make the worker re-read its clock. For tests driving a fake clock."""
    state = _state
    if state is None:
        return
    with state.cv:
        state.cv.notify_all()


def stop(timeout: float = 1.0) -> None:
    """Stop the worker and forget the queue. For tests and worker reload."""
    global _state
    state = _state
    if state is None:
        return
    with state.cv:
        state.stop.set()
        state.cv.notify_all()
    thread = state.thread
    if (
        thread is not None
        and thread.ident is not None
        and thread is not threading.current_thread()
    ):
        thread.join(timeout)
    with _state_lock():
        if _state is state:
            _state = None


def queued() -> int:
    state = _state
    if state is None or state.pid != os.getpid():
        return 0
    with state.cv:
        return len(state.items)


def _flush_at_exit() -> None:
    state = _state
    if state is None or state.pid != os.getpid():
        return
    try:
        flush(float(_settings().FLUSH_ON_EXIT_SECONDS))
    except Exception:  # pragma: no cover - interpreter teardown
        pass


def _after_fork_in_child() -> None:
    """Give a forked child fresh locks, an empty queue and no worker.

    The parent's worker thread does not exist in the child, and any lock it
    held at the moment of the fork stays held forever there. The parent's
    backlog stays the parent's: the child delivering it too would double it.
    """
    global _state
    _state = None
    for pid in [p for p in _state_locks if p != os.getpid()]:
        _state_locks.pop(pid, None)
    from . import transport
    from ._capture import _limiter

    transport._after_fork_in_child()
    _limiter.after_fork()


if hasattr(os, "register_at_fork"):  # POSIX; the pid check covers the rest
    os.register_at_fork(after_in_child=_after_fork_in_child)


__all__ = ["enqueue", "flush", "wait_idle", "stop", "queued", "wake", "DROPPED_METRIC"]

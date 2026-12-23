"""The owner's delivery worker on PostgreSQL: its own connection, kept honest.

Owner mode writes from a background thread, on that thread's own database
connection. A connection that thread never gives back is one backend held
for the life of every process that ever captured; a transaction it held open
between events would pin row versions and locks indefinitely. Measured from
the server's side (``pg_stat_activity``), because that is where both cost.

PostgreSQL only: collected when ``STAPEL_ALERTS_TEST_DB=postgres``.
"""
import os
import threading
import time

import pytest
from django.db import connection, connections

import stapel_alerts
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]


def _other_backends() -> list[str]:
    """States of every backend on the test database except this one."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT state FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )
        return [row[0] for row in cursor.fetchall()]


def _eventually(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.fixture
def persistent_connections(monkeypatch):
    """A host with CONN_MAX_AGE set: the case where nothing closes for us."""
    monkeypatch.setitem(connections.settings["default"], "CONN_MAX_AGE", 60)


@pytest.fixture
def gated_record(monkeypatch):
    """The worker's store of one event, paused right AFTER the event "first"
    is stored and committed: the worker is then between events, connection
    open, inside its batch."""
    from stapel_alerts import transport

    real = transport._record_bounded
    gate = threading.Event()
    reached = threading.Event()

    def _record(payload, source):
        result = real(payload, source)
        if payload.get("message") == "first":
            reached.set()
            gate.wait(10)
        return result

    monkeypatch.setattr(transport, "_record_bounded", _record)
    yield gate, reached
    gate.set()


def test_the_worker_gives_its_connection_back_when_idle(settings, persistent_connections):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    assert _other_backends() == []

    assert capture("one") is True
    assert stapel_alerts.flush(3) is True
    assert ErrorEvent.objects.filter(message="one").count() == 1

    # Idle with CONN_MAX_AGE=60: still no backend left behind.
    assert _eventually(lambda: _other_backends() == []), _other_backends()


def test_the_worker_holds_no_transaction_between_events(
    settings, persistent_connections, gated_record
):
    gate, reached = gated_record
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}

    assert capture("first") is True
    assert reached.wait(3)
    assert capture("second") is True

    # "first" is stored and the worker is past it with its connection open:
    # committed and idle, never "idle in transaction".
    assert ErrorEvent.objects.filter(message="first").count() == 1
    assert _other_backends() == ["idle"]

    gate.set()
    assert stapel_alerts.flush(3) is True
    assert ErrorEvent.objects.filter(message="second").count() == 1


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_fork_with_the_worker_connected_leaves_both_processes_working(
    settings, persistent_connections, gated_record
):
    """Forked while the parent's worker sits between events with an open
    connection. The child opens its own and stores its event; the parent's
    connection is not disturbed by the child and finishes its batch."""
    gate, reached = gated_record
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}

    assert capture("first") is True
    assert reached.wait(3)

    pid = os.fork()
    if pid == 0:  # pragma: no cover - runs in the child
        code = 1
        try:
            if capture("from the child") and stapel_alerts.flush(5):
                code = 0
        finally:
            os._exit(code)

    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert ErrorEvent.objects.filter(message="from the child").count() == 1

    gate.set()
    assert capture("after the fork") is True
    assert stapel_alerts.flush(3) is True
    assert ErrorEvent.objects.filter(message="after the fork").count() == 1
    assert _eventually(lambda: _other_backends() == []), _other_backends()

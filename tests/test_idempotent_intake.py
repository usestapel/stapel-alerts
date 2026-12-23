"""Idempotent intake: one event, one row, one count — however often it arrives.

``capture()`` mints an ``event_id`` (uuid4) that rides the queue, the outage
buffer and the wire. The store keeps one event per ``(source, event_id)``,
where the source is the service the reporter's key authenticates — never
the body's claim — so two reporters cannot cancel each other's events. A
second arrival of one key is a no-op answered as a duplicate: no row, no
counter, no regression, no notification. An event without an id (a 0.5.2 or
older reporter) is stored exactly as before.
"""
import json
import uuid

import pytest

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent, Issue, ReceivedEvent, Service

from .intake_harness import REPORTER, drain, stored_messages, wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


def _body(*events) -> bytes:
    return json.dumps({"events": list(events)}).encode()


def _event(message: str, event_id=None, **extra) -> dict:
    event = {"message": message, "level": "error", "context": {}, **extra}
    if event_id is not None:
        event["event_id"] = str(event_id)
    return event


def test_capture_mints_one_uuid_per_event_and_the_wire_carries_it(wire):
    for i in range(3):
        assert capture(f"minted-{i}") is True
    assert stapel_alerts.flush(3) is True

    events = [e for body in wire.bodies for e in json.loads(body)["events"]]
    ids = [e.get("event_id") for e in events]
    assert len(ids) == 3 and len(set(ids)) == 3, ids
    assert all(uuid.UUID(i).version == 4 for i in ids)


def test_a_held_event_keeps_its_id_across_attempts(wire):
    wire.plan = ["down"]
    assert capture("held") is True
    assert stapel_alerts.flush(3) is False
    drain()
    first, second = (json.loads(b)["events"][0]["event_id"] for b in wire.bodies)
    assert first == second


def test_a_lost_answer_is_redelivered_and_stored_once(wire):
    """The store wrote the batch; the answer timed out; the reporter sent it
    again. One row per event, and the issue counted each once."""
    wire.plan = ["lost"]
    for i in range(5):
        assert capture(f"lost-answer-{i}") is True
    drain()

    assert wire.outcomes[0] == "lost" and len(wire.bodies) >= 2
    assert ErrorEvent.objects.count() == 5
    assert sum(Issue.objects.values_list("count", flat=True)) == 5


def test_the_receiver_answers_a_redelivery_as_duplicates(wire):
    events = [_event(f"again-{i}", uuid.uuid4()) for i in range(4)]
    status, first = wire.post(_body(*events))
    assert status == 202
    assert json.loads(first)["accepted"] == 4

    status, second = wire.post(_body(*events))
    assert status == 202, second
    answer = json.loads(second)
    assert answer["accepted"] == 0
    assert answer["duplicates"] == 4
    assert ErrorEvent.objects.count() == 4
    assert sum(Issue.objects.values_list("count", flat=True)) == 4


def test_a_duplicate_of_an_event_from_before_a_fix_does_not_regress_it(wire):
    from stapel_alerts.services import mark_fixed

    early = _event("before the fix", uuid.uuid4())
    wire.post(_body(early))
    issue = Issue.objects.get()
    mark_fixed(issue, version="1.2.3")

    wire.post(_body(early))
    issue.refresh_from_db()
    assert issue.status == "fixed"
    assert issue.count == 1
    assert issue.count_since_fix == 0


def test_an_event_capped_away_is_still_a_duplicate(wire, settings):
    """The per-issue cap deletes event rows while a re-delivery can still
    arrive: the key outlives the row."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "EVENTS_PER_ISSUE": 2}
    events = [_event("same bug", uuid.uuid4()) for _ in range(5)]
    wire.post(_body(*events))
    assert ErrorEvent.objects.count() == 2

    status, answer = wire.post(_body(*events))
    assert json.loads(answer)["duplicates"] == 5
    assert Issue.objects.get().count == 5


def test_two_reporters_with_the_same_event_id_are_both_stored(wire):
    """The key is (source, event_id): a reporter that reuses another's id —
    by bug or by intent — does not suppress the other's event."""
    _, other_key = Service.create_with_key("svc-search")
    shared = uuid.uuid4()

    _, a = wire.post(_body(_event("from billing", shared)))
    _, b = wire.post(_body(_event("from search", shared)), key=other_key)
    assert json.loads(a)["accepted"] == 1
    assert json.loads(b)["accepted"] == 1
    assert set(ErrorEvent.objects.values_list("service", flat=True)) == {REPORTER, "svc-search"}


def test_a_body_claiming_another_service_does_not_choose_the_source(wire):
    """The key is the identity: a reporter cannot claim another's source to
    pre-empt its ids; at most it suppresses its own duplicates."""
    _, other_key = Service.create_with_key("svc-search")
    shared = uuid.uuid4()
    wire.post(_body(_event("real", shared)))
    _, answer = wire.post(_body(_event("spoof", shared, service=REPORTER)), key=other_key)
    assert json.loads(answer)["accepted"] == 1
    assert ErrorEvent.objects.count() == 2


def test_a_staff_replay_is_scoped_to_the_service_it_names(wire, staff_client):
    """No key: the operator replays on behalf of the named service."""
    event = _event("replayed", uuid.uuid4())
    wire.post(_body(event))
    response = staff_client.post(
        "/alerts/api/v1/report",
        data={"events": [{**event, "service": REPORTER}]},
        format="json",
    )
    assert response.status_code == 202
    assert response.json()["duplicates"] == 1
    assert ErrorEvent.objects.count() == 1


def test_an_old_reporter_without_ids_is_stored_as_before(wire):
    """0.5.2 behaviour, unchanged: no id, no duplicate check — a batch sent
    twice is stored twice."""
    events = [_event(f"old-{i}") for i in range(3)]
    for _ in range(2):
        status, answer = wire.post(_body(*events))
        assert status == 202
        answer = json.loads(answer)
        assert (answer["accepted"], answer["ignored"], answer["unstorable"]) == (3, 0, 0)
    assert ErrorEvent.objects.count() == 6


def test_an_id_that_is_not_a_uuid_is_stored_without_the_check(wire):
    """A broken reporter's id is repaired away, not refused."""
    event = _event("bad id", "not-a-uuid")
    for _ in range(2):
        status, _ = wire.post(_body(event))
        assert status == 202
    assert ErrorEvent.objects.count() == 2


def test_owner_mode_scopes_its_own_captures_to_its_service(settings):
    from stapel_alerts.models import ReceivedEvent

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    assert capture("local", service="svc-claimed") is True
    assert stapel_alerts.flush(3) is True
    row = ReceivedEvent.objects.get()
    assert row.source == "svc-owner"
    assert ErrorEvent.objects.get().service == "svc-claimed"


def test_owner_mode_stores_a_redelivered_local_event_once(settings, monkeypatch):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    real = transport._store_locally
    seen = []

    def _twice(payloads):
        seen.extend(payloads)
        return real(payloads) and real(payloads)

    monkeypatch.setattr(transport, "_store_locally", _twice)
    assert capture("local once") is True
    assert stapel_alerts.flush(3) is True
    assert seen and ErrorEvent.objects.count() == 1
    assert Issue.objects.get().count == 1


def test_the_same_buffer_delivered_by_two_workers_is_stored_once(wire):
    """Two reporter processes that both hold one buffer (a fork before the
    0.5.0 repair, a replayed dump): sequential here, concurrent on
    PostgreSQL in ``test_concurrent_intake``."""
    wire.plan = lambda index, body: "down"
    for i in range(30):
        assert capture(f"two-workers-{i}") is True
    assert stapel_alerts.flush(3) is False
    copy = transport.buffer.peek()
    assert len(copy) == 30

    wire.plan = lambda index, body: "ok"
    drain()
    assert transport._send(copy, 100) == []
    assert ErrorEvent.objects.count() == 30
    assert sum(Issue.objects.values_list("count", flat=True)) == 30


def test_the_ledger_is_swept_after_its_window(settings):
    from datetime import timedelta

    from django.core.management import call_command
    from django.utils import timezone

    from stapel_alerts.models import ReceivedEvent

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "INTAKE_LEDGER_DAYS": 7}
    old = ReceivedEvent.objects.create(source="svc", event_id=uuid.uuid4())
    ReceivedEvent.objects.filter(pk=old.pk).update(received_at=timezone.now() - timedelta(days=8))
    fresh = ReceivedEvent.objects.create(source="svc", event_id=uuid.uuid4())

    call_command("alerts_sweep", "--dry-run")
    assert ReceivedEvent.objects.count() == 2
    call_command("alerts_sweep")
    assert list(ReceivedEvent.objects.values_list("pk", flat=True)) == [fresh.pk]


def test_a_redelivery_after_the_ledger_window_is_stored_again(wire):
    """P9, the documented limit: past INTAKE_LEDGER_DAYS the key is gone and
    a re-delivery is a second row. Pinned so a change of it is a decision."""
    from datetime import timedelta

    from django.core.management import call_command
    from django.utils import timezone

    released = {"yes": False}
    wire.plan = lambda index, body: "lost" if index == 0 else "ok" if released["yes"] else "down"
    assert capture("buffered-long") is True
    assert stapel_alerts.flush(3) is False
    ReceivedEvent.objects.update(received_at=timezone.now() - timedelta(days=8))
    call_command("alerts_sweep")
    released["yes"] = True
    drain()
    assert stored_messages().count("buffered-long") == 2


@pytest.mark.postgres
def test_a_new_event_behind_a_lagging_id_sequence_is_held_not_a_duplicate(wire):
    """A data-only restore or a replication switchover leaves the ledger's id
    sequence behind its rows: the insert then violates the PRIMARY KEY, not
    ``(source, event_id)``. That is no duplicate; the event is held and
    stored once the sequence has moved past the rows."""
    from django.db import connection

    old = [transport.wire_event({"event_id": str(uuid.uuid4()), "message": f"old-{i}"}) for i in range(5)]
    assert transport.deliver(old, respect_backoff=False) is True
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setval(pg_get_serial_sequence('alerts_received_event', 'id'), "
            "(SELECT MIN(id) FROM alerts_received_event), false)"
        )

    new = [transport.wire_event({"event_id": str(uuid.uuid4()), "message": f"new-{i}"}) for i in range(5)]
    assert transport.deliver(new, respect_backoff=False) is False
    assert not [m for m in stored_messages() if m.startswith("new-")]
    assert sorted(e["message"] for e in transport.buffer.peek()) == [f"new-{i}" for i in range(5)]

    # The failed inserts moved the sequence past the rows.
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(m for m in stored_messages() if m.startswith("new-")) == [f"new-{i}" for i in range(5)]
    assert ReceivedEvent.objects.count() == 10


def test_owner_mode_holds_its_captures_while_the_ledger_table_is_missing(settings):
    """New code before ``migrate`` in a monolith: the store cannot write, and
    the captures wait in the buffer instead of being lost."""
    from django.db import connection

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000, "NOTIFY": "none"}
    with connection.schema_editor() as editor:
        editor.delete_model(ReceivedEvent)
    try:
        assert capture("before migrate") is True
        assert stapel_alerts.flush(3) is False
        assert [e["message"] for e in transport.buffer.peek()] == ["before migrate"]
        assert transport.buffer.down_since is not None
    finally:
        with connection.schema_editor() as editor:
            editor.create_model(ReceivedEvent)
    drain()
    assert stored_messages() == ["before migrate"]


def test_owner_mode_holds_one_event_it_cannot_store_beside_stored_ones(settings, monkeypatch):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-owner", "RATE_LIMIT": 1000, "NOTIFY": "none", "RETRY_BACKOFF": [],
    }
    from stapel_alerts import services

    real = services.record

    def _record(**kwargs):
        if kwargs.get("message") == "flaky":
            raise RuntimeError("lock timeout")
        return real(**kwargs)

    monkeypatch.setattr(services, "record", _record)
    events = [transport.wire_event({"event_id": str(uuid.uuid4()), "message": m})
              for m in ("before", "flaky", "after")]
    assert transport.deliver(events, respect_backoff=False) is False
    assert sorted(stored_messages()) == ["after", "before"]
    assert [e["message"] for e in transport.buffer.peek()] == ["flaky"]
    assert transport.buffer.down_since is None
    monkeypatch.setattr(services, "record", real)
    assert transport.deliver([], respect_backoff=False) is True
    assert sorted(stored_messages()) == ["after", "before", "flaky"]


@pytest.mark.postgres
def test_another_sources_key_behind_a_lagging_sequence_is_no_duplicate():
    """The same id from another source is another key: with the ledger's
    sequence behind its rows the insert fails on the primary key, and the
    existence check must ask for THIS source's key, or a new event is
    answered as a duplicate of another service's."""
    from django.db import IntegrityError, connection

    from stapel_alerts import services

    event_id = uuid.uuid4()
    services.record(message="from a", service="svc-a", event_id=event_id, source="svc-a")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT setval(pg_get_serial_sequence('alerts_received_event', 'id'), "
            "(SELECT MIN(id) FROM alerts_received_event), false)"
        )
    with pytest.raises(IntegrityError):
        services.record(message="from b", service="svc-b", event_id=event_id, source="svc-b")
    stored = services.record(message="from b", service="svc-b", event_id=event_id, source="svc-b")
    assert stored is not services.DUPLICATE
    assert sorted(stored_messages()) == ["from a", "from b"]

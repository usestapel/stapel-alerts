"""The Sentry forward is at least once per stored event.

The forward runs after the commit (``on_commit``), outside the issue lock. A
process that dies between the commit and that hook has stored the event and
claimed its ``event_id`` but never forwarded it; the reporter, which got no
answer, sends it again, and the re-delivery is a duplicate. The ledger row
remembers whether the forward ran (``forwarded_at``), and a duplicate of an
event whose forward never ran forwards it.
"""
import json
import uuid

import pytest
from django.db import transaction

from stapel_alerts import sentry
from stapel_alerts.models import ErrorEvent, ReceivedEvent

from .intake_harness import wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def forwarded(monkeypatch):
    sent = []

    def _forward(event):
        sent.append(event.message)
        return f"sentry-{len(sent)}"

    monkeypatch.setattr(sentry, "forward", _forward)
    return sent


def _body(event_id, message="charge failed"):
    return json.dumps({"events": [{"event_id": event_id, "message": message}]}).encode()


def test_a_forward_lost_with_the_process_is_made_on_the_redelivery(wire, monkeypatch, forwarded):
    event_id = str(uuid.uuid4())
    with monkeypatch.context() as died:
        # The process dies after the commit: no post-commit hook runs.
        died.setattr(transaction, "on_commit", lambda fn, using=None, robust=False: None)
        status, _ = wire.post(_body(event_id))
    assert status == 202
    assert ErrorEvent.objects.count() == 1 and forwarded == []

    status, content = wire.post(_body(event_id))
    assert status == 202 and json.loads(content)["duplicates"] == 1
    assert forwarded == ["charge failed"]
    assert ErrorEvent.objects.get().sentry_event_id == "sentry-1"
    assert ReceivedEvent.objects.get().forwarded_at is not None


def test_a_forwarded_event_is_not_forwarded_again(wire, forwarded):
    event_id = str(uuid.uuid4())
    for _ in range(3):
        status, _ = wire.post(_body(event_id))
        assert status == 202
    assert forwarded == ["charge failed"]


def test_without_a_dsn_a_duplicate_forwards_nothing(wire, monkeypatch, settings):
    calls = []
    monkeypatch.setattr(sentry, "dsn", lambda: "")
    real = sentry.forward
    monkeypatch.setattr(sentry, "forward", lambda event: calls.append(event) or real(event))
    event_id = str(uuid.uuid4())
    with monkeypatch.context() as died:
        died.setattr(transaction, "on_commit", lambda fn, using=None, robust=False: None)
        wire.post(_body(event_id))
    wire.post(_body(event_id))
    assert ReceivedEvent.objects.get().forwarded_at is not None
    wire.post(_body(event_id))
    assert len(calls) == 1


def test_a_duplicate_of_an_event_capped_away_forwards_nothing(wire, monkeypatch, forwarded):
    event_id = str(uuid.uuid4())
    with monkeypatch.context() as died:
        died.setattr(transaction, "on_commit", lambda fn, using=None, robust=False: None)
        wire.post(_body(event_id))
    ErrorEvent.objects.all().delete()
    status, _ = wire.post(_body(event_id))
    assert status == 202 and forwarded == []

"""A NUL or a lone surrogate in a context key or value never makes an event
unstorable.

PostgreSQL's jsonb refuses ``\\u0000``, and UTF-8 refuses a lone surrogate.
``capture()`` walks its context through ``json_safe``, which cleans both;
``wire_event`` cleans a context it is handed raw, and the store cleans again
before writing, for an older reporter and a host calling ``record()``. The
fingerprint is not taken over the context, so it does not move.
"""
import uuid

import pytest

from stapel_alerts import normalise, redaction, services, transport

from .intake_harness import stored_messages

pytestmark = pytest.mark.django_db(transaction=True)

DIRTY = {"k": "a\x00b", "a\x00": 1, "nested": [{"x\ud800": "y\x00"}]}
CLEAN = {"k": "a�b", "a�": 1, "nested": [{"x�": "y�"}]}


def test_wire_event_cleans_a_raw_context():
    event = transport.wire_event({"event_id": str(uuid.uuid4()), "message": "m", "context": DIRTY})
    assert event["context"] == CLEAN


def test_the_store_redaction_cleans_keys_and_values():
    assert redaction.redact(DIRTY) == CLEAN
    assert redaction.redact(DIRTY, bounded=False) == CLEAN


def test_the_fingerprint_does_not_read_the_context():
    before = normalise.fingerprint("m", service="s", exc_class="", message="m")
    services.record(message="m", service="s", context=DIRTY)
    from stapel_alerts.models import Issue

    assert Issue.objects.get().fingerprint == before


@pytest.mark.postgres
def test_a_host_record_with_a_nul_in_its_context_is_stored():
    event = services.record(message="nul-ctx", service="svc", context=DIRTY, event_id=uuid.uuid4())
    event.refresh_from_db()
    assert event.context == CLEAN


@pytest.mark.postgres
def test_an_owner_event_with_a_nul_in_its_context_is_stored(settings):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000, "NOTIFY": "none", "RETRY_BACKOFF": []}
    payload = {"event_id": str(uuid.uuid4()), "message": "nul-owner", "context": DIRTY}
    assert transport.deliver([payload], respect_backoff=False) is True
    assert stored_messages() == ["nul-owner"]

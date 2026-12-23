"""A context json cannot encode as-is must keep its KEYS, because redaction
works by key name.

The contract: ``capture()`` takes a JSON-safe deep copy of the caller's
context (keys made strings, cycles cut, unknown objects as their type name); the
redaction (``services.redact``, core's ``REDACT_FIELDS``) is applied by the
STORE, in ``services.record`` — in process for an owner, at the receiving
end of ``POST /report`` for a reporter. A reporter's wire therefore carries
the copied context; what must never happen is a copy that hides a secret's
key from the store, so that it is stored in clear.
"""
import json
import uuid

import pytest

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent

pytestmark = pytest.mark.django_db

SECRETS = ("Bearer leaked-token-value", "hunter2-password")


def _with_uuid_key():
    return {
        "authorization": SECRETS[0],
        "password": SECRETS[1],
        "by_user": {uuid.UUID(int=7): 2},
    }


def _circular():
    context = {"authorization": SECRETS[0], "nested": {"password": SECRETS[1]}}
    context["nested"]["parent"] = context
    return context


def _tuple_key():
    return {"password": SECRETS[1], "grid": {(1, 2): "cell"}, "token": SECRETS[0]}


CONTEXTS = [
    pytest.param(_with_uuid_key, id="uuid-key"),
    pytest.param(_circular, id="cycle"),
    pytest.param(_tuple_key, id="tuple-key"),
]


def _assert_redacted(stored: dict) -> None:
    text = json.dumps(stored)
    for secret in SECRETS:
        assert secret not in text, text
    assert "***" in text


@pytest.mark.parametrize("make_context", CONTEXTS)
def test_owner_mode_stores_the_redaction_not_the_secret(settings, make_context):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}

    assert capture("with an awkward context", context=make_context()) is True
    assert stapel_alerts.flush(2) is True

    event = ErrorEvent.objects.get(message="with an awkward context")
    _assert_redacted(event.context)


@pytest.mark.parametrize("make_context", CONTEXTS)
def test_reporter_mode_keys_survive_the_wire_and_the_owner_redacts(
    settings, monkeypatch, api_client, make_context
):
    """The reporter's real encoding (``_encode``) through the owner's real
    receiver: what is stored is redacted."""
    from stapel_alerts.models import Service

    _, key = Service.create_with_key("svc-billing")
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 1000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": key,
        "NOTIFY": "none",
    }
    bodies = []
    monkeypatch.setattr(transport, "_post", lambda batch: bodies.append(transport._encode(batch)) or True)

    assert capture("reported awkward context", context=make_context()) is True
    assert stapel_alerts.flush(2) is True
    assert len(bodies) == 1

    sent = json.dumps(json.loads(bodies[0])["events"][0]["context"])
    # The keys a store redacts by are on the wire as keys.
    assert '"password":' in sent

    response = api_client.post(
        "/alerts/api/v1/report",
        data=bodies[0],
        content_type="application/json",
        HTTP_X_SERVICE_KEY=key,
    )
    assert response.status_code == 202, response.content
    _assert_redacted(ErrorEvent.objects.get(message="reported awkward context").context)


def test_the_copy_walks_and_never_flattens_a_container():
    copied = transport.json_safe(_circular())
    assert copied["authorization"] == SECRETS[0]  # copied, redaction is the store's
    assert copied["nested"]["password"] == SECRETS[1]
    assert copied["nested"]["parent"] == "<cycle>"
    assert transport.json_safe({uuid.UUID(int=7): {"k": object}})["00000000-0000-0000-0000-000000000007"]["k"].startswith("<class")

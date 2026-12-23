"""Secret names the store redacts beyond core's ``REDACT_FIELDS``, and the
values an unknown-object rule must not erase.

Core's list (``STAPEL_OBSERVABILITY["REDACT_FIELDS"]``) is the base; this
module adds the header and form names a request context carries
(``services.ALERTS_REDACT_FIELDS``). Matching ignores case and treats ``-``
and ``_`` as the same character.
"""
import ipaddress
import json

import pytest
from django.utils.translation import gettext_lazy

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent, Service

pytestmark = pytest.mark.django_db(transaction=True)

NAMES = [
    "set-cookie", "x-api-key", "x_api_key", "api-key", "secret_key",
    "proxy-authorization", "x-auth-token", "x-csrftoken", "csrftoken",
    "sessionid", "session_id", "accesstoken", "new_password", "password1",
    "password2",
]


def _variants(name: str) -> dict:
    swapped = name.replace("-", "\0").replace("_", "-").replace("\0", "_")
    keys = {name, name.upper(), swapped, swapped.title(), f"HTTP_{name.upper().replace('-', '_')}"}
    return {key: f"secret-{i}-{name}" for i, key in enumerate(sorted(keys))}


def _assert_redacted(context: dict, variants: dict) -> None:
    text = json.dumps(context)
    for key, secret in variants.items():
        assert secret not in text, (key, text)
    assert all(v == "***" for v in context["h"].values()), context


@pytest.mark.parametrize("name", NAMES)
def test_owner_mode_redacts_the_name_in_every_spelling(settings, name):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 100000}
    variants = _variants(name)

    assert capture(f"owner {name}", context={"h": variants}) is True
    assert stapel_alerts.flush(2) is True
    _assert_redacted(ErrorEvent.objects.get().context, variants)


@pytest.mark.parametrize("name", NAMES)
def test_reporter_mode_redacts_the_name_in_every_spelling(settings, monkeypatch, api_client, name):
    _, key = Service.create_with_key("svc-billing")
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 100000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": key,
        "NOTIFY": "none",
    }
    bodies = []
    monkeypatch.setattr(transport, "_post", lambda batch: bodies.append(transport._encode(batch)) or True)
    variants = _variants(name)

    assert capture(f"reported {name}", context={"h": variants}) is True
    assert stapel_alerts.flush(2) is True
    response = api_client.post(
        "/alerts/api/v1/report", data=bodies[0], content_type="application/json",
        HTTP_X_SERVICE_KEY=key,
    )
    assert response.status_code == 202, response.content
    _assert_redacted(ErrorEvent.objects.get().context, variants)


def test_core_names_are_still_redacted_and_near_misses_are_not(settings):
    from stapel_alerts.services import redact

    out = redact({"password": "a", "Authorization": "b", "password_hint": "c", "csrf": "d"})
    assert out == {"password": "***", "Authorization": "***", "password_hint": "c", "csrf": "d"}


def test_lazy_strings_and_addresses_keep_their_text():
    copied = transport.json_safe(
        {
            "lazy": gettext_lazy("Not found"),
            "v4": ipaddress.ip_address("10.0.0.1"),
            "v6": ipaddress.ip_address("::1"),
            "net": ipaddress.ip_network("10.0.0.0/8"),
            "iface": ipaddress.ip_interface("10.0.0.1/24"),
        }
    )
    assert copied == {
        "lazy": "Not found",
        "v4": "10.0.0.1",
        "v6": "::1",
        "net": "10.0.0.0/8",
        "iface": "10.0.0.1/24",
    }


@pytest.mark.parametrize("key", ["secretKey", "apiKey", "xApiKey", "sessionId", "newPassword", "clientSecret", "accessToken"])
def test_camel_case_names_are_matched(key):
    from stapel_alerts.services import redact

    assert redact({key: "v"}) == {key: "***"}


@pytest.mark.parametrize("key", ["passwordHint", "tokenCount", "myToken"])
def test_camel_case_near_misses_are_not(key):
    from stapel_alerts.services import redact

    assert redact({key: "v"}) == {key: "v"}

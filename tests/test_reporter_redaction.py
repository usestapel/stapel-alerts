"""A secret in a context never leaves the reporting process in clear.

``capture()`` applies the store's key-name rule (``redaction.redact``: core's
``REDACT_FIELDS`` plus ``ALERTS_REDACT_FIELDS``, case, ``-``/``_`` and
camelCase alike, per segment of a key) to its walked copy of the context
BEFORE the event is queued. The store applies it again, as a second layer.

The leak test reads what actually leaves: the item handed to the delivery
queue (serialised as it was at that moment) and the encoded HTTP body, byte
for byte, as the reporter wrote it to the wire — not only the stored row,
which the store's own redaction would keep clean either way. Its inversion
breaks the reporter-side rule and shows the same test seeing the leak, so a
green run means the bytes were looked at.
"""
import copy
import json

import pytest

import stapel_alerts
from stapel_alerts import _delivery, redaction
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent

from .intake_harness import wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)

SECRETS = {
    "password": "LEAK-password-1",
    "X-Api-Key": "LEAK-header-2",
    "accessToken": "LEAK-camel-3",
    "HTTP_AUTHORIZATION": "LEAK-meta-4",
    "Cls.TOKEN": "LEAK-segment-5",
    "set-cookie": "LEAK-cookie-6",
}


def _context():
    return {
        "password": SECRETS["password"],
        "headers": {"X-Api-Key": SECRETS["X-Api-Key"], "Accept": "application/json"},
        "user": {"accessToken": SECRETS["accessToken"], "id": 7},
        "meta": [("HTTP_AUTHORIZATION", SECRETS["HTTP_AUTHORIZATION"]), ("PATH_INFO", "/x")],
        "Cls.TOKEN": SECRETS["Cls.TOKEN"],
        "response": {"set-cookie": SECRETS["set-cookie"]},
    }


@pytest.fixture
def queued(monkeypatch):
    """Every payload handed to the delivery queue, serialised at hand-off."""
    seen: list[str] = []
    real = _delivery.enqueue

    def _enqueue(payload):
        seen.append(json.dumps(payload))
        return real(payload)

    monkeypatch.setattr(_delivery, "enqueue", _enqueue)
    return seen


def _leaks(text: str) -> list[str]:
    return [name for name, value in SECRETS.items() if value in text]


@pytest.mark.parametrize("broken", [False, True], ids=["redacted", "inversion-rule-broken"])
def test_no_secret_is_queued_or_sent(wire, queued, monkeypatch, broken):
    if broken:
        monkeypatch.setattr(redaction, "redact", lambda context, **kwargs: context)

    context = _context()
    before = copy.deepcopy(context)
    assert capture("with secrets", context=context) is True
    assert stapel_alerts.flush(3) is True

    on_queue = _leaks("".join(queued))
    on_wire = _leaks(b"".join(wire.bodies).decode())
    assert queued and wire.bodies, "nothing was observed"
    if broken:
        assert set(on_queue) == set(SECRETS) and set(on_wire) == set(SECRETS)
    else:
        assert on_queue == [] and on_wire == []

    # The store's own layer keeps the row clean in both cases.
    stored = json.dumps(ErrorEvent.objects.get().context)
    assert _leaks(stored) == []
    # The caller's object is not touched.
    assert context == before


def test_ordinary_keys_and_their_values_travel(wire):
    """Only names are matched: a value under an ordinary key is not read —
    which is also the limit (a secret inside such a value is NOT redacted)."""
    context = {"password_hint": "the dog", "token_count": 3, "note": "token=abc"}
    assert capture("ordinary", context=context) is True
    assert stapel_alerts.flush(3) is True
    sent = json.loads(wire.bodies[-1])["events"][0]["context"]
    assert sent == context


def test_owner_mode_stores_what_it_stored_before(settings):
    """In-process: redacted at capture and again in the store, same row."""
    from stapel_alerts.services import redact
    from stapel_alerts.transport import json_safe

    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}
    assert capture("owner", context=_context()) is True
    assert stapel_alerts.flush(3) is True
    assert ErrorEvent.objects.get().context == redact(json_safe(_context()))


def test_the_reporter_redacts_without_cutting_the_copy():
    """The walked copy's own bounds and markers survive the reporter's pass;
    the store's bounded pass over it equals its pass over the original."""
    from stapel_alerts.transport import TRUNCATED, json_safe

    walked = json_safe({"s": "y" * 5000, "rows": [{"token": "t", "i": i} for i in range(1000)]})
    sent = redaction.redact(walked, bounded=False)
    assert len(sent["rows"]) > 50 and sent["rows"][-1] == TRUNCATED
    assert sent["rows"][0]["token"] == "***"
    assert sent["s"].endswith(TRUNCATED)
    assert redaction.redact(sent) == redaction.redact(walked)


def test_the_store_still_redacts_an_old_reporters_context(wire):
    body = json.dumps(
        {"events": [{"message": "old", "context": {"Authorization": "LEAK-old-7"}}]}
    ).encode()
    status, _ = wire.post(body)
    assert status == 202
    assert "LEAK-old-7" not in json.dumps(ErrorEvent.objects.get().context)


# ── containers outside ``context`` ───────────────────────────────────────


def _sent(wire) -> str:
    return b"".join(wire.bodies).decode()


def test_a_dict_message_is_never_stringified(wire, queued):
    """P8: ``capture({"password": ...})`` — the message is the type name, the
    content travels walked and redacted in the context."""
    assert capture({"password": "LEAK-message-7", "order": 42}) is True
    assert stapel_alerts.flush(3) is True
    assert "LEAK-message-7" not in _sent(wire) and "LEAK-message-7" not in "".join(queued)
    row = ErrorEvent.objects.get()
    assert row.message == "<dict>"
    assert row.context["message"]["order"] == 42
    assert row.context["message"]["password"] != "LEAK-message-7"


@pytest.mark.parametrize(
    "value, message",
    [(["token", "LEAK-list-8"], "<list>"), (7, "7"), (2.5, "2.5"), (True, "True"), (None, "")],
)
def test_a_non_text_message_is_its_text_or_its_type_name(wire, value, message):
    assert capture(value) is True
    assert stapel_alerts.flush(3) is True
    assert ErrorEvent.objects.get().message == message
    assert "LEAK-list-8" not in _sent(wire)


def test_an_exception_whose_argument_is_a_dict_is_redacted_in_message_and_trace(wire, queued):
    payload = {"password": "LEAK-" + "exc-9", "id": 3}
    try:
        try:
            raise KeyError("inner")
        except KeyError as inner:
            raise ValueError(payload) from inner
    except ValueError as exc:
        assert capture(exc) is True
    assert stapel_alerts.flush(3) is True
    assert "LEAK-exc-9" not in _sent(wire) and "LEAK-exc-9" not in "".join(queued)
    row = ErrorEvent.objects.get()
    assert row.message.startswith("ValueError: {") and '"id": 3' in row.message
    assert row.trace.rstrip().endswith(row.message), row.trace[-200:]
    assert "KeyError: 'inner'" in row.trace


def test_a_logged_dict_argument_is_redacted(wire, queued):
    """``logger.error("payload %s", {...})`` formats the dict into the message."""
    import logging

    logging.getLogger("probe.app").error("payload %s", {"api_key": "LEAK-" + "log-10", "n": 1})
    logging.getLogger("probe.app").error({"secret": "LEAK-" + "log-11"})
    assert stapel_alerts.flush(3) is True
    assert "LEAK-log-10" not in _sent(wire) and "LEAK-log-11" not in _sent(wire)
    messages = sorted(ErrorEvent.objects.values_list("message", flat=True))
    assert messages[0] == "<dict>"
    assert messages[1].startswith("payload {") and "'n': 1" in messages[1]

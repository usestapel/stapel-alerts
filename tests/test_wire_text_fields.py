"""A text field that is not text is repaired, never refused — and never a repr.

The receiver repairs each event before validating it (``wire_event``), so an
older or broken reporter's batch is stored rather than held. A number or a
bool in a text field is its text; any other value (a dict, a list) is its
type name. Its ``repr`` would carry what key-name redaction cannot see: a
``{"password": ...}`` sent as a ``message`` would be stored in clear.
"""
import json

import pytest

from stapel_alerts.models import ErrorEvent
from stapel_alerts.transport import wire_event

from .intake_harness import wire_fixture  # noqa: F401 - fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("plain", "plain"),
        (42, "42"),
        (1.5, "1.5"),
        (True, "True"),
        (None, ""),
        ({"password": "LEAK"}, "<dict>"),
        (["token", "LEAK"], "<list>"),
    ],
)
def test_a_text_field_becomes_text_or_its_type_name(value, expected):
    assert wire_event({"message": value, "trace": value})["message"] == expected


def test_a_dict_message_is_stored_without_its_content(wire):
    body = json.dumps(
        {"events": [{"message": {"password": "LEAK-1"}, "trace": ["LEAK-2"], "release": 7}]}
    ).encode()
    status, _ = wire.post(body)
    assert status == 202
    row = ErrorEvent.objects.get()
    assert (row.message, row.trace, row.release) == ("<dict>", "<list>", "7")

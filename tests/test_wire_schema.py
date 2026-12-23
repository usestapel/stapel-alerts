"""The wire schema a receiver states is one fixed rule.

A reporter believes a refusal ``invalid`` only from a receiver that states
its own ``WIRE_SCHEMA``. That is sound only while one number means one rule:
each number is pinned here to the shape of ``ReportEventSerializer``, so a
change to what the serializer accepts fails until the number is bumped (and
the new shape pinned under the new number). And the shapes schema 1 accepts
are pinned too: a receiver must never get stricter under the same number.
"""
import hashlib
import json

import pytest

from stapel_alerts.serializers import MAX_BATCH, WIRE_SCHEMA, ReportEventSerializer, ReportSerializer

#: WIRE_SCHEMA -> sha256 of ``_shape()``. Never edit an entry: add one.
SHAPES = {
    1: "d35333118de2d606eaca5c22298862a58d41f992d095603df8f998033c0a461f",
}


def _shape() -> list:
    fields = []
    for name, field in sorted(ReportEventSerializer().fields.items()):
        fields.append({
            "name": name,
            "type": type(field).__name__,
            "required": field.required,
            "allow_null": field.allow_null,
            "allow_blank": getattr(field, "allow_blank", None),
            "min_value": getattr(field, "min_value", None),
            "max_value": getattr(field, "max_value", None),
            "max_length": getattr(field, "max_length", None),
            "choices": sorted(map(str, getattr(field, "choices", {}) or {})),
        })
    from rest_framework import serializers

    hooks = sorted(
        name for name in dir(ReportEventSerializer)
        if name.startswith("validate_") or (
            name == "validate" and ReportEventSerializer.validate is not serializers.Serializer.validate
        )
    )
    events = ReportSerializer().fields["events"]
    return [fields, hooks, {"max_length": events.max_length, "allow_empty": events.allow_empty}]


def _digest() -> str:
    return hashlib.sha256(json.dumps(_shape(), sort_keys=True, default=str).encode()).hexdigest()


def test_the_schema_number_names_one_shape():
    assert SHAPES.get(WIRE_SCHEMA) == _digest(), (
        "ReportEventSerializer changed: bump serializers.WIRE_SCHEMA and pin the new "
        f"shape under it ({_digest()}); a reporter must not believe a different rule"
    )


#: What schema 1 accepts. A receiver on schema 1 must keep accepting all of it.
ACCEPTED_BY_SCHEMA_1 = [
    {},
    {"message": "", "trace": "", "service": "", "release": "", "request_path": "",
     "trace_id": "", "exc_class": "", "context": {}},
    {"level": "warning", "kind": "log", "environment": "staging"},
    {"user_id": None, "event_id": None, "occurred_at": None},
    {"user_id": "6f1c3b0e-2d4a-4b7e-9a51-0c2d3e4f5a6b",
     "event_id": "0b8a7c6d-5e4f-4a3b-9c2d-1e0f9a8b7c6d"},
    {"occurred_at": "2026-12-23T10:00:00"},
    {"occurred_at": "2026-12-23T10:00:00+03:00"},
    {"occurred_at": "2026-12-23T10:00:00.123456Z"},
    {"occurrences": 1},
    {"occurrences": 2**31 - 1},
    {"context": {"nested": {"list": [1, 2.5, None, True, "x"]}}},
    {"message": "m" * 60000, "trace": "t" * 60000},
]


@pytest.mark.parametrize("event", ACCEPTED_BY_SCHEMA_1)
def test_schema_1_never_gets_stricter(event):
    if WIRE_SCHEMA != 1:
        pytest.skip("pinned for schema 1")
    serializer = ReportSerializer(data={"events": [event]})
    assert serializer.is_valid(), serializer.errors


def test_a_full_batch_is_accepted():
    assert ReportSerializer(data={"events": [{}] * MAX_BATCH}).is_valid()

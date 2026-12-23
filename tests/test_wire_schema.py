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
    1: "4d2caf37908d0048b2ff227844c9a92bd81a609380ec82d2c3dc71f460dd6e09",
}


#: Code versioned with its own package: hashed by name and declared
#: parameters only, never by source, so the digest does not move with the
#: DRF, Django or Python version in the CI matrix.
_FOREIGN = ("rest_framework", "django", "builtins", "collections", "abc")
#: Declared kwargs that document a field and validate nothing.
_DOCS_ONLY = {"help_text", "label", "style"}


def _foreign(obj) -> bool:
    module = getattr(obj, "__module__", "") or ""
    return module.split(".")[0] in _FOREIGN


def _name(obj) -> str:
    return f"{getattr(obj, '__module__', '')}.{getattr(obj, '__qualname__', type(obj).__qualname__)}"


def _code(obj) -> str:
    """*obj*'s source as its tokens, comments and docstrings left out: an
    edit to a comment is no change of rule, and tokens read the same on
    every Python in the matrix."""
    import inspect
    import io
    import textwrap
    import tokenize

    try:
        source = textwrap.dedent(inspect.getsource(obj))
    except (OSError, TypeError):
        return _name(obj)
    kept, previous = [], tokenize.NEWLINE
    skip = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT}
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.STRING and previous in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            continue
        if token.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            previous = token.type
        elif token.type not in (tokenize.COMMENT, tokenize.NL):
            previous = token.type
        if token.type not in skip:
            kept.append(token.string)
    return "".join(kept)


def _value(value):
    """A declared parameter, canonical: callables by name (and code, when it
    is not foreign), validators by class and parameters."""
    import re

    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _value(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern, "flags": value.flags}
    if callable(value) and not isinstance(value, type) and hasattr(value, "__code__"):
        return {"callable": _name(value), "code": None if _foreign(value) else _code(value)}
    if isinstance(value, type):
        return {"class": _name(value), "code": None if _foreign(value) else _code(value)}
    cls = type(value)
    params = {k: _value(v) for k, v in sorted(vars(value).items()) if not k.startswith("_")} if hasattr(value, "__dict__") else {}
    return {"class": _name(cls), "code": None if _foreign(cls) else _code(cls), "params": params}


def _methods(cls) -> dict:
    """The code of every method this library (or a host) defines on *cls*
    or its own bases, and their ``Meta.validators``."""
    out = {}
    for klass in cls.__mro__:
        if _foreign(klass):
            continue
        for name, member in vars(klass).items():
            if callable(member) and hasattr(member, "__code__"):
                out.setdefault(name, _code(member))
        meta = vars(klass).get("Meta")
        if meta is not None and getattr(meta, "validators", None):
            out.setdefault("Meta.validators", _value(meta.validators))
    return out


def _field(field) -> dict:
    cls = type(field)
    own_validators = [v for v in field.validators if not _foreign(v if callable(v) and hasattr(v, "__code__") else type(v))]
    return {
        "class": _name(cls),
        "class_code": [_code(k) for k in cls.__mro__ if not _foreign(k)],
        "kwargs": {k: _value(v) for k, v in sorted(field._kwargs.items()) if k not in _DOCS_ONLY},
        "validators": _value(own_validators),
        "required": field.required,
        "allow_null": field.allow_null,
        "allow_blank": getattr(field, "allow_blank", None),
        "min_value": getattr(field, "min_value", None),
        "max_value": getattr(field, "max_value", None),
        "min_length": getattr(field, "min_length", None),
        "max_length": getattr(field, "max_length", None),
        "choices": sorted(map(str, getattr(field, "choices", {}) or {})),
    }


def _shape(event_cls=ReportEventSerializer, report_cls=ReportSerializer) -> dict:
    """What decides whether an event is ``invalid``: each field (class, its
    code when it is this library's, declared kwargs, every validator that is
    not DRF's own), every method the serializers define (``validate``,
    ``validate_<field>``, ``to_internal_value``...), and the batch bound.

    DRF's and Django's own code is named, never hashed: what they validate is
    decided by the parameters declared here, and their source changes with
    their release."""
    events = report_cls().fields["events"]
    return {
        "fields": {name: _field(f) for name, f in sorted(event_cls().fields.items())},
        "event_methods": _methods(event_cls),
        "report_methods": _methods(report_cls),
        "batch": {
            "max_length": events.max_length,
            "min_length": getattr(events, "min_length", None),
            "allow_empty": events.allow_empty,
        },
    }


def _digest(event_cls=ReportEventSerializer, report_cls=ReportSerializer) -> str:
    shape = _shape(event_cls, report_cls)
    return hashlib.sha256(json.dumps(shape, sort_keys=True, default=str).encode()).hexdigest()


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


# ── the pin sees every way to tighten the rule ───────────────────────────

from rest_framework import serializers as drf  # noqa: E402


def _no_plus(value):
    if "+" in value:
        raise drf.ValidationError("no build metadata")


class _Same(ReportEventSerializer):
    pass


class _FunctionValidator(ReportEventSerializer):
    release = drf.CharField(required=False, allow_blank=True, default="", validators=[_no_plus])


class _FieldMethod(ReportEventSerializer):
    def validate_release(self, value):
        _no_plus(value)
        return value


class _Validate(ReportEventSerializer):
    def validate(self, attrs):
        return attrs


class _TighterValidate(ReportEventSerializer):
    def validate(self, attrs):
        if attrs.get("release", "").startswith("v"):
            raise drf.ValidationError("no v prefix")
        return attrs


class _MaxLength(ReportEventSerializer):
    release = drf.CharField(required=False, allow_blank=True, default="", max_length=32)


class _NoBlank(ReportEventSerializer):
    release = drf.CharField(required=False, allow_blank=False, default="")


class _Required(ReportEventSerializer):
    release = drf.CharField(required=True, allow_blank=True)


class _Slug(drf.CharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not value.replace(".", "").isalnum():
            raise drf.ValidationError("not a slug")
        return value


class _ClassSwap(ReportEventSerializer):
    release = _Slug(required=False, allow_blank=True, default="")


class _Appended(ReportEventSerializer):
    def get_fields(self):
        fields = super().get_fields()
        fields["release"].validators.append(_no_plus)
        return fields


def _report_of(event_cls):
    return type("Report", (ReportSerializer,), {"events": event_cls(many=True, max_length=MAX_BATCH)})


def test_an_unchanged_subclass_has_the_pinned_digest():
    assert _digest(_Same, _report_of(_Same)) == _digest()


@pytest.mark.parametrize(
    "mutant",
    [_FunctionValidator, _FieldMethod, _Validate, _MaxLength, _NoBlank, _Required, _ClassSwap, _Appended],
    ids=lambda c: c.__name__,
)
def test_a_tightened_rule_fails_the_pin(mutant):
    assert _digest(mutant, _report_of(mutant)) != _digest()


def test_a_tightened_validate_moves_the_digest():
    assert _digest(_TighterValidate, _report_of(_TighterValidate)) != _digest(_Validate, _report_of(_Validate))


def test_a_lower_batch_bound_fails_the_pin():
    smaller = type("Report", (ReportSerializer,), {"events": ReportEventSerializer(many=True, max_length=10)})
    assert _digest(ReportEventSerializer, smaller) != _digest()

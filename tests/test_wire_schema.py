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
import re
import sys
import types

import pytest

from stapel_alerts.serializers import MAX_BATCH, WIRE_SCHEMA, ReportEventSerializer, ReportSerializer

#: WIRE_SCHEMA -> sha256 of ``_shape()``. Never edit an entry: add one.
SHAPES = {
    1: "535eeec071337145cab27f78345652ab57b012757acad39d7050e7a824900242",
}


#: Code versioned with its own package: hashed by name and declared
#: parameters only, never by source, so the digest does not move with the
#: DRF, Django or Python version in the CI matrix. The standard library too.
_FOREIGN = ("rest_framework", "django", "builtins", "collections", "abc")
#: Declared kwargs that document a field and validate nothing.
_DOCS_ONLY = {"help_text", "label", "style"}
#: Attributes of a declared object that point back up the serializer tree.
_BACK_REFERENCES = {"parent", "root", "context"}


def _foreign(obj) -> bool:
    if isinstance(obj, types.ModuleType):
        module = obj.__name__
    else:
        module = getattr(obj, "__module__", "") or ""
    root = module.split(".")[0]
    return root in _FOREIGN or root in sys.stdlib_module_names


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
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.STRING and previous in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                continue
            if token.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
                previous = token.type
            elif token.type not in (tokenize.COMMENT, tokenize.NL):
                previous = token.type
            if token.type not in skip:
                kept.append(token.string)
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # A lambda's source is the line around it: hash that line whole.
        return source
    return "".join(kept)


def _value(value, path=frozenset()):
    """A declared parameter, canonical: callables by name (and code, when it
    is not foreign), validators by class and parameters, a field (a
    ``child=``) as its own shape."""
    from rest_framework.fields import Field

    if isinstance(value, Field):
        return _field(value)
    if id(value) in path:
        return "<cycle>"
    path = path | {id(value)}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_value(v, path) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_value(v, path) for v in value), key=repr)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(k): _value(v, path) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, re.Pattern):
        return {"pattern": value.pattern, "flags": value.flags}
    if callable(value) and not isinstance(value, type) and hasattr(value, "__code__"):
        return {"callable": _name(value), "code": None if _foreign(value) else _code(value)}
    if isinstance(value, type):
        return {"class": _name(value), "code": None if _foreign(value) else _code(value)}
    cls = type(value)
    params = (
        {k: _value(v, path) for k, v in sorted(vars(value).items())
         if not k.startswith("_") and k not in _BACK_REFERENCES}
        if hasattr(value, "__dict__") else {}
    )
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


_CONSTANTS = (str, int, float, bool, bytes, tuple, list, dict, set, frozenset, re.Pattern, type(None))


def _code_objects(code):
    yield code
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            yield from _code_objects(const)


def _functions_of(obj):
    if isinstance(obj, type):
        for member in vars(obj).values():
            if isinstance(member, property):
                member = member.fget
            member = getattr(member, "__func__", member)
            if isinstance(member, types.FunctionType):
                yield member
    elif isinstance(obj, types.FunctionType):
        yield obj


def _refs(roots) -> dict:
    """The globals the code in *roots* reads, followed through: a constant
    or a regex by its value, a function or a class that is not foreign by
    its code (and what that code reads in turn), a name read off a module
    that is not foreign as that attribute. Names are sorted, so the digest
    does not depend on the order a Python version lists them in."""
    out: dict = {}
    seen: set = set()
    todo = list(roots)

    def _take(key, value):
        if key in out:
            return
        if isinstance(value, (types.FunctionType, type)):
            if _foreign(value):
                return
            out[key] = {"code": _code(value)}
            todo.append(value)
        elif isinstance(value, _CONSTANTS):
            out[key] = {"value": _value(value)}

    while todo:
        for func in _functions_of(todo.pop()):
            if id(func) in seen:
                continue
            seen.add(id(func))
            names = sorted({n for code in _code_objects(func.__code__) for n in code.co_names})
            scope = func.__globals__
            for name in names:
                if name not in scope:
                    continue
                value = scope[name]
                if isinstance(value, types.ModuleType):
                    if _foreign(value):
                        continue
                    for attr in names:
                        if hasattr(value, attr):
                            _take(f"{value.__name__}.{attr}", getattr(value, attr))
                    continue
                _take(f"{func.__module__}.{name}", value)
    return dict(sorted(out.items()))


def _own_roots(*serializers) -> list:
    """The classes and validators of this library (or a host) the rule runs."""
    roots = []
    for serializer in serializers:
        roots += [k for k in type(serializer).__mro__ if not _foreign(k)]
        for field in serializer.fields.values():
            fields = [field] + [v for k, v in field._kwargs.items() if k == "child"]
            for f in fields:
                roots += [k for k in type(f).__mro__ if not _foreign(k)]
                for v in f.validators:
                    target = v if isinstance(v, types.FunctionType) else type(v)
                    if not _foreign(target):
                        roots.append(target)
    return roots


def _shape(report_cls=ReportSerializer) -> dict:
    """What decides whether an event is ``invalid``: each field of the event
    serializer *report_cls* validates its ``events`` by (class, its code when
    it is this library's, declared kwargs, every validator that is not DRF's
    own, a ``child=`` as its own shape), every method the serializers define
    (``validate``, ``validate_<field>``, ``to_internal_value``...), the
    globals that code reads (``_refs``), and the batch bound.

    DRF's, Django's and the standard library's own code is named, never
    hashed: what they validate is decided by the parameters declared here,
    and their source changes with their release."""
    report = report_cls()
    events = report.fields["events"]
    event = events.child
    return {
        "fields": {name: _field(f) for name, f in sorted(event.fields.items())},
        "event_methods": _methods(type(event)),
        "report_methods": _methods(report_cls),
        "refs": _refs(_own_roots(event, report)),
        "batch": {
            "max_length": events.max_length,
            "min_length": getattr(events, "min_length", None),
            "allow_empty": events.allow_empty,
        },
    }


def _digest(report_cls=None) -> str:
    """The digest of the rule *report_cls* validates by; by default the
    ``ReportSerializer`` the receiver's verdict (``views._validate_each``)
    uses."""
    if report_cls is None:
        from stapel_alerts import views

        report_cls = views.ReportSerializer
    shape = _shape(report_cls)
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
    assert _digest(_report_of(_Same)) == _digest()


@pytest.mark.parametrize(
    "mutant",
    [_FunctionValidator, _FieldMethod, _Validate, _MaxLength, _NoBlank, _Required, _ClassSwap, _Appended],
    ids=lambda c: c.__name__,
)
def test_a_tightened_rule_fails_the_pin(mutant):
    assert _digest(_report_of(mutant)) != _digest()


def test_a_tightened_validate_moves_the_digest():
    assert _digest(_report_of(_TighterValidate)) != _digest(_report_of(_Validate))


def test_a_lower_batch_bound_fails_the_pin():
    smaller = type("Report", (ReportSerializer,), {"events": ReportEventSerializer(many=True, max_length=10)})
    assert _digest(smaller) != _digest()


# ── the pin reads what the verdict reads ─────────────────────────────────


def test_the_pin_reads_the_child_the_report_serializer_validates_by():
    """The verdict validates by ``ReportSerializer``; a stricter child swapped
    in there, with ``ReportEventSerializer`` itself unchanged, is a new rule."""
    assert _digest(report_cls=_report_of(_MaxLength)) != _digest()


def test_the_pin_reads_the_serializer_the_verdict_path_uses():
    from stapel_alerts import views

    assert views.ReportSerializer is ReportSerializer


def _alnum_only(value):
    return value.isalnum()


_RELEASE_LIMIT = 64
_RELEASE_PATTERN = __import__("re").compile(r"^[\w.+-]*$")


def _release_ok(value):
    return bool(_RELEASE_PATTERN.match(value))


class _ByGlobals(ReportEventSerializer):
    def validate_release(self, value):
        if len(value) > _RELEASE_LIMIT or not _release_ok(value):
            raise drf.ValidationError("bad release")
        return value


@pytest.mark.parametrize(
    "name, value",
    [
        ("_RELEASE_LIMIT", 8),
        ("_RELEASE_PATTERN", __import__("re").compile(r"^[\w.]*$")),
        ("_release_ok", _alnum_only),
    ],
    ids=["constant", "regex", "helper"],
)
def test_a_tightened_global_a_method_reads_fails_the_pin(monkeypatch, name, value):
    report = _report_of(_ByGlobals)
    before = _digest(report_cls=report)
    monkeypatch.setitem(globals(), name, value)
    assert _digest(report_cls=report) != before


class _Tags(ReportEventSerializer):
    tags = drf.ListField(child=drf.CharField(max_length=10), required=False)


class _ShortTags(ReportEventSerializer):
    tags = drf.ListField(child=drf.CharField(max_length=5), required=False)


class _Labels(ReportEventSerializer):
    labels = drf.DictField(child=drf.IntegerField(min_value=0), required=False)


class _PositiveLabels(ReportEventSerializer):
    labels = drf.DictField(child=drf.IntegerField(min_value=1), required=False)


def test_a_field_with_a_child_is_pinned_by_its_child():
    assert _digest(report_cls=_report_of(_Tags)) != _digest(report_cls=_report_of(_ShortTags))
    assert _digest(report_cls=_report_of(_Labels)) != _digest(report_cls=_report_of(_PositiveLabels))

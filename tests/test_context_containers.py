"""Every container that can carry a secret's KEY reaches the store's
redaction as keys, never as one flattened string; anything else is bounded.

Each context below is put through both real paths: owner mode (capture ->
worker -> ``services.record``) and reporter mode (the reporter's real
``transport._encode`` -> the owner's real ``POST /report``). What is stored
must carry the redaction marker and never the secret.
"""
import collections
import dataclasses
import enum
import json
import time
import types
from collections.abc import MutableMapping

import pytest
from django.http import QueryDict
from django.http.request import HttpHeaders

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent
from stapel_alerts.services import redact

pytestmark = pytest.mark.django_db

PASSWORD = "hunter2-password-value"
TOKEN = "Bearer leaked-token-value"


class _EnvLike(MutableMapping):
    """An ``os.environ``-shaped mapping: a Mapping, not a dict."""

    def __init__(self, data):
        self._data = dict(data)

    def __getitem__(self, key):
        return self._data[key]

    def __setitem__(self, key, value):
        self._data[key] = value

    def __delitem__(self, key):
        del self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)

    def __repr__(self):
        return f"environ({self._data!r})"


class _StrField(str, enum.Enum):
    PASSWORD = "password"


class _NamedOnly(str, enum.Enum):
    PASSWORD = "pw"


class _PlainField(enum.Enum):
    TOKEN = 1


class _Key(str):
    def __str__(self):
        return "renamed"


@dataclasses.dataclass
class _Creds:
    user: str
    password: str


_Pair = collections.namedtuple("_Pair", "user password")


class _ModelLike:
    """The shape of a pydantic v2 model: fields declared on the class."""

    model_fields = {"user": None, "password": None}

    def __init__(self, user, password):
        self.user = user
        self.password = password

    def __repr__(self):
        return f"_ModelLike(user={self.user!r}, password={self.password!r})"


class _Opaque:
    def __init__(self):
        self.password = PASSWORD

    def __repr__(self):
        return f"_Opaque(password={self.password!r})"


def _contexts():
    secret = {"password": PASSWORD, "authorization": TOKEN}
    return {
        "mappingproxy": {"h": types.MappingProxyType(dict(secret))},
        "http-headers": {
            "headers": HttpHeaders({"HTTP_AUTHORIZATION": TOKEN, "HTTP_COOKIE": PASSWORD})
        },
        "querydict": {"q": QueryDict(f"password={PASSWORD}&token={TOKEN}")},
        "environ-like": {"env": _EnvLike(secret)},
        "chainmap": {"c": collections.ChainMap({"password": PASSWORD}, {"token": TOKEN})},
        "userdict": {"u": collections.UserDict(secret)},
        "str-enum-key": {_StrField.PASSWORD: PASSWORD, "token": TOKEN},
        "str-enum-name-only": {_NamedOnly.PASSWORD: PASSWORD, "token": TOKEN},
        "plain-enum-key": {_PlainField.TOKEN: TOKEN, "password": PASSWORD},
        "tuple-key": {("user", "password"): PASSWORD, ("auth", "token"): TOKEN},
        "dataclass": {"creds": _Creds("u", PASSWORD), "token": TOKEN},
        "namedtuple": {"pair": _Pair("u", PASSWORD), "token": TOKEN},
        "model-like": {"m": _ModelLike("u", PASSWORD), "token": TOKEN},
        "opaque-object": {"o": _Opaque(), "token": TOKEN},
        "meta-pairs": {
            "meta": [("HTTP_AUTHORIZATION", TOKEN), ("HTTP_COOKIE", PASSWORD), ("PATH_INFO", "/x")]
        },
        "frozenset-of-pairs": {"s": frozenset({("password", PASSWORD)}), "token": TOKEN},
    }


CASES = sorted(_contexts())


def _assert_redacted(stored) -> None:
    text = json.dumps(stored)
    for secret in (PASSWORD, TOKEN):
        assert secret not in text, text
        assert secret.split()[-1] not in text, text
    assert "***" in text, text


@pytest.mark.parametrize("case", CASES)
def test_owner_mode_stores_the_redaction(settings, case):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 1000}

    assert capture(f"owner {case}", context=_contexts()[case]) is True
    assert stapel_alerts.flush(2) is True

    _assert_redacted(ErrorEvent.objects.get(message=f"owner {case}").context)


@pytest.mark.parametrize("case", CASES)
def test_reporter_mode_wire_and_receiver_redact(settings, monkeypatch, api_client, case):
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
    monkeypatch.setattr(
        transport, "_post", lambda batch: bodies.append(transport._encode(batch)) or True
    )

    assert capture(f"reported {case}", context=_contexts()[case]) is True
    assert stapel_alerts.flush(2) is True
    assert len(bodies) == 1

    response = api_client.post(
        "/alerts/api/v1/report",
        data=bodies[0],
        content_type="application/json",
        HTTP_X_SERVICE_KEY=key,
    )
    assert response.status_code == 202, response.content
    assert json.loads(response.content)["accepted"] == 1
    _assert_redacted(ErrorEvent.objects.get(message=f"reported {case}").context)


# ── the copy itself ────────────────────────────────────────────────────


def test_a_mapping_is_walked_not_flattened():
    copied = transport.json_safe({"h": types.MappingProxyType({"password": PASSWORD})})
    assert copied == {"h": {"password": PASSWORD}}


def test_keys_become_plain_strings():
    copied = transport.json_safe(
        {_StrField.PASSWORD: 1, _PlainField.TOKEN: 2, _Key("raw"): 3, _NamedOnly.PASSWORD: 4}
    )
    assert set(copied) == {"password", "_PlainField.TOKEN", "raw", "_NamedOnly.PASSWORD=pw"}
    assert all(type(k) is str for k in copied)


def test_an_unknown_object_is_its_type_name_and_a_known_scalar_is_kept():
    import datetime
    import decimal
    import uuid

    copied = transport.json_safe(
        {
            "o": _Opaque(),
            "u": uuid.UUID(int=7),
            "d": decimal.Decimal("1.5"),
            "t": datetime.datetime(2026, 1, 2, 3, 4, 5),
            "b": b"bytes",
            "cls": object,
        }
    )
    assert copied["o"] == "<_Opaque>"
    assert copied["u"] == "00000000-0000-0000-0000-000000000007"
    assert copied["d"] == "1.5"
    assert copied["t"] == "2026-01-02T03:04:05"
    assert copied["b"] == "b'bytes'"
    assert copied["cls"].startswith("<class")


def test_a_generator_is_not_consumed():
    gen = (x for x in (PASSWORD, "second"))
    copied = transport.json_safe({"g": gen})
    assert copied == {"g": "<generator>"}
    assert next(gen) == PASSWORD


def test_redact_walks_any_mapping_and_pairs():
    assert redact({"h": types.MappingProxyType({"Password": PASSWORD})}) == {"h": {"Password": "***"}}
    assert redact({"meta": [["HTTP_AUTHORIZATION", TOKEN], ["PATH_INFO", "/x"]]}) == {
        "meta": [["HTTP_AUTHORIZATION", "***"], ["PATH_INFO", "/x"]]
    }
    assert redact({_StrField.PASSWORD: PASSWORD}) == {"password": "***"}


@pytest.mark.parametrize(
    "key, secret",
    [
        ("password", True),
        ("Authorization", True),
        ("('user', 'password')", True),
        ("_PlainField.TOKEN", True),
        ("HTTP_COOKIE", True),
        ("user.password", True),
        ("password_hint", False),
        ("token_count", False),
        ("passwords", False),
        ("PATH_INFO", False),
    ],
)
def test_the_key_matcher(key, secret):
    assert (redact({key: "v"})[key] == "***") is secret


# ── bounded size ───────────────────────────────────────────────────────


def _nodes(value) -> int:
    if isinstance(value, dict):
        return 1 + sum(_nodes(v) for v in value.values())
    if isinstance(value, list):
        return 1 + sum(_nodes(v) for v in value)
    return 1


def test_a_huge_context_is_bounded_and_fast():
    huge = {
        "rows": [{"i": i, "blob": "x" * 10_000} for i in range(50_000)],
        "wide": {f"k{i}": i for i in range(200_000)},
        "long": "y" * 5_000_000,
    }
    started = time.perf_counter()
    copied = transport.json_safe(huge)
    elapsed = time.perf_counter() - started

    encoded = json.dumps(copied)
    assert _nodes(copied) <= transport.JSON_SAFE_MAX_NODES + 64
    assert len(encoded) <= transport.JSON_SAFE_MAX_CHARS + 64 * transport.JSON_SAFE_MAX_NODES
    assert "<truncated>" in encoded
    assert elapsed < 0.5, elapsed


@pytest.mark.parametrize(
    "huge",
    [
        pytest.param(list(range(1_000_000)), id="long-list"),
        pytest.param({f"k{i}": i for i in range(1_000_000)}, id="wide-mapping"),
        pytest.param(set(range(1_000_000)), id="big-set"),
    ],
)
def test_the_node_budget_holds_without_strings(huge):
    started = time.perf_counter()
    copied = transport.json_safe({"x": huge})
    elapsed = time.perf_counter() - started

    assert _nodes(copied) <= transport.JSON_SAFE_MAX_NODES + 1
    assert "<truncated>" in json.dumps(copied)
    assert elapsed < 0.5, elapsed


def test_a_long_string_is_capped_with_a_marker():
    copied = transport.json_safe({"s": "z" * 100_000})
    assert len(copied["s"]) <= transport.JSON_SAFE_MAX_STRING + len("<truncated>")
    assert copied["s"].endswith("<truncated>")


def test_a_small_context_is_copied_whole():
    small = {"a": [1, 2, {"b": "c" * 100}], "d": None}
    assert transport.json_safe(small) == small


def test_capture_of_a_huge_context_is_fast_and_sends_a_bounded_body(settings, monkeypatch):
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 1000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": "k",
        "NOTIFY": "none",
    }
    bodies = []
    monkeypatch.setattr(
        transport, "_post", lambda batch: bodies.append(transport._encode(batch)) or True
    )
    huge = {"rows": [{"i": i, "blob": "x" * 10_000} for i in range(50_000)]}

    started = time.perf_counter()
    assert capture("huge context", context=huge) is True
    elapsed = time.perf_counter() - started
    assert stapel_alerts.flush(2) is True

    assert elapsed < 0.5, elapsed
    assert len(bodies) == 1
    assert len(bodies[0]) < 400_000, len(bodies[0])
    assert b"<truncated>" in bodies[0]

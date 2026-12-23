"""Key-name redaction of an event context — one rule, applied in two places.

A reporter applies it before an event is queued (``_capture``), so a secret
never leaves the process in clear; the store applies it again before a row is
written (``services.record``), for a reporter older than this rule and for a
host that calls ``record()`` directly. The rule only reads key names: no
model, no database, importable in a process that holds no store.

What is redacted (the value becomes ``"***"``):

* a mapping entry whose KEY names a secret (``is_secret_key``) — the names are
  core's ``REDACT_FIELDS`` (read at call time) plus ``ALERTS_REDACT_FIELDS``;
* the second item of a two-item list whose first item is such a name
  (``request.META.items()``, a set of pairs).

What is NOT redacted: a secret inside a VALUE under an ordinary key
(``{"note": "token=abc"}``), in ``message``, ``trace`` or ``request_path``.
Nothing here reads values.
"""
from __future__ import annotations

import re

#: Context strings are cut to this before storage.
MAX_CONTEXT_VALUE = 2000

#: How deep ``redact`` walks; deeper is ``"<deep>"``.
MAX_DEPTH = 4

#: List items kept per list.
MAX_ITEMS = 50

REDACTED = "***"

#: Names redacted on top of core's ``REDACT_FIELDS``: the header and form
#: names a request context carries. Compared after ``_normalise_name``.
ALERTS_REDACT_FIELDS = (
    "set-cookie", "x-api-key", "api-key", "secret_key", "proxy-authorization",
    "x-auth-token", "x-csrftoken", "csrftoken", "sessionid", "session_id",
    "accesstoken", "new_password", "password1", "password2",
)


_CASE_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _normalise_name(name: str) -> str:
    return str(name).lower().replace("-", "_")


def _name_forms(name: str) -> tuple[str, ...]:
    """The spellings a key is matched in: as written, and with ``_`` at each
    camelCase boundary (``secretKey`` -> ``secret_key``)."""
    plain = _normalise_name(name)
    split = _normalise_name(_CASE_BOUNDARY.sub("_", str(name)))
    return (plain,) if split == plain else (plain, split)


def secret_names() -> frozenset:
    """Core's ``REDACT_FIELDS`` (read at call time) plus
    ``ALERTS_REDACT_FIELDS``, normalised: lower case, ``-`` as ``_``."""
    try:
        from stapel_core.observability.conf import observability_settings

        core = tuple(observability_settings.REDACT_FIELDS or ())
    except Exception:  # pragma: no cover - a library must not need the setting
        core = ()
    return frozenset(_normalise_name(f) for f in (*core, *ALERTS_REDACT_FIELDS))


#: Separators between the segments of a stringified composite key
#: (``"('user', 'password')"``, ``"Cls.TOKEN"``, ``"user.password"``).
#: ``_`` and ``-`` are part of a name: ``access_token`` is one segment.
_KEY_SEGMENT_SEPARATOR = re.compile(r"[^a-z0-9_]+")
#: Django's ``request.META`` spelling of a header (``HTTP_AUTHORIZATION``).
_META_HEADER_PREFIX = "http_"


def is_secret_key(name: str, secret: frozenset) -> bool:
    """Whether a context key names a secret.

    Exact match against *secret* (``secret_names()``), ignoring case,
    treating ``-`` as ``_`` and a camelCase boundary as ``_`` too, applied to
    the whole key and to each segment of it, where segments are split on any
    character other than a letter, digit, ``_`` or ``-``; a segment with
    Django's ``HTTP_`` header prefix also matches without it.
    ``password_hint`` and ``passwords`` do not match ``password``.
    """
    candidates = []
    for form in _name_forms(name):
        candidates += [form, *(s for s in _KEY_SEGMENT_SEPARATOR.split(form) if s)]
    for candidate in candidates:
        if candidate in secret:
            return True
        if candidate.startswith(_META_HEADER_PREFIX) and candidate[len(_META_HEADER_PREFIX):] in secret:
            return True
    return False


def redact(context, *, bounded: bool = True) -> dict:
    """A copy of *context* with secret-bearing entries replaced by ``"***"``.

    Never mutates its argument. Every mapping is walked (any
    ``collections.abc.Mapping``, keys made plain strings as in
    ``transport.json_safe``), lists and tuples too. ``bounded`` (the store's
    form) also cuts: deeper than ``MAX_DEPTH`` is ``"<deep>"``, a list keeps
    ``MAX_ITEMS``, a string ``MAX_CONTEXT_VALUE`` characters. Unbounded (the
    reporter's form, over a copy ``json_safe`` already bounded) only
    redacts, so the copy's visible ``"<truncated>"`` markers travel.
    Idempotent, and the bounded form of the unbounded one is the bounded form
    of the input: the reporter and the store can both apply it.
    """
    if not context:
        return {}
    secret = secret_names()
    from collections.abc import Mapping

    from .transport import _key

    def _walk(value, depth=0):
        if bounded and depth > MAX_DEPTH:
            return "<deep>"
        if isinstance(value, Mapping):
            out = {}
            for k, v in list(value.items()):
                name = _key(k)
                out[name] = REDACTED if is_secret_key(name, secret) else _walk(v, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            if len(value) == 2 and isinstance(value[0], str) and is_secret_key(value[0], secret):
                return [_walk(value[0], depth + 1), REDACTED]
            return [_walk(v, depth + 1) for v in (value[:MAX_ITEMS] if bounded else value)]
        if isinstance(value, str):
            text = str.__str__(value)
            return text[:MAX_CONTEXT_VALUE] if bounded else text
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return f"<{type(value).__name__}>"

    return _walk(context)


__all__ = [
    "ALERTS_REDACT_FIELDS",
    "MAX_CONTEXT_VALUE",
    "REDACTED",
    "is_secret_key",
    "redact",
    "secret_names",
]

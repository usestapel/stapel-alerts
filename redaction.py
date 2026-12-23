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
import sys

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
    of the input: the reporter and the store can both apply it. NULs and lone
    surrogates in keys and strings are replaced with U+FFFD
    (``transport.clean_text``), one character for one.
    """
    if not context:
        return {}
    secret = secret_names()
    from collections.abc import Mapping

    from .transport import _key, clean_text

    def _walk(value, depth=0):
        if bounded and depth > MAX_DEPTH:
            return "<deep>"
        if isinstance(value, Mapping):
            out = {}
            for k, v in list(value.items()):
                name = clean_text(_key(k))
                out[name] = REDACTED if is_secret_key(name, secret) else _walk(v, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            if len(value) == 2 and isinstance(value[0], str) and is_secret_key(value[0], secret):
                return [_walk(value[0], depth + 1), REDACTED]
            return [_walk(v, depth + 1) for v in (value[:MAX_ITEMS] if bounded else value)]
        if isinstance(value, str):
            # NUL and lone surrogates: PostgreSQL's jsonb and UTF-8 refuse them.
            text = clean_text(value)
            return text[:MAX_CONTEXT_VALUE] if bounded else text
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return f"<{type(value).__name__}>"

    return _walk(context)


#: The longest text ``safe_repr`` builds; the store keeps no more of a
#: message (``services.MAX_TRACE``).
MAX_TEXT = 60000
#: How deep ``safe_repr`` walks; deeper is ``"<deep>"``.
MAX_REPR_DEPTH = 32


def safe_str(value) -> str:
    """``str(value)`` with every value under a secret key name masked.

    The text 0.5.2 put in a message, character for character, whenever no
    secret name occurs in it, so the fingerprint taken over it is the same.
    An object with its own ``__str__`` (a str, a number, a uuid, an exception
    class that defines one) is that text; an exception with the default one
    is its arguments as ``str`` prints them; anything else is ``safe_repr``.
    """
    try:
        if isinstance(value, str):
            return str.__str__(value)
        if isinstance(value, BaseException):
            if type(value).__str__ is not BaseException.__str__:
                return str(value)
            args = value.args
            if not args:
                return ""
            if len(args) == 1:
                return safe_str(args[0])
            return safe_repr(args)
        if type(value).__str__ is object.__str__:
            return safe_repr(value)
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def safe_repr(value) -> str:
    """``repr(value)`` with every value under a secret key name masked.

    Walked, and rendered exactly as ``repr`` renders them: dicts, lists,
    tuples, sets and frozensets (their own ``__repr__`` only),
    ``OrderedDict``, ``defaultdict``, ``deque``, dict views, exceptions with
    the default ``__repr__``; str, bytes, numbers, None, stdlib value types
    (uuid, Decimal, date/time, Enum, paths, ip addresses) and objects with
    ``object.__repr__`` (type and address) are their ``repr``.

    Any other object (a class, a function, a dataclass, a namedtuple, an
    object with its own ``__repr__``) is its own ``repr``, as 0.5.2 printed
    it, with each ``name=value`` and ``'name': value`` in that text whose
    name is a secret masked (``mask_text``). That is a reading of text, not
    of structure: a repr that prints a secret in any other form
    (``<Conn postgres://u:secret@db>``) keeps it.

    A masked string is ``'***'``; a masked int is
    ``normalise.INT_PLACEHOLDER``, which the fingerprint reads exactly as it
    reads the number. Bounded by ``MAX_TEXT`` and ``MAX_REPR_DEPTH``.
    """
    try:
        out: list[str] = []
        _Repr(secret_names(), out).render(value, 0)
        text = "".join(out)
        return text[:MAX_TEXT]
    except Exception:
        return f"<{type(value).__name__}>"


class _Full(Exception):
    pass


class _Repr:
    def __init__(self, secret: frozenset, out: list) -> None:
        self.secret = secret
        self.out = out
        self.size = 0
        self.path: set[int] = set()

    def emit(self, text: str) -> None:
        self.out.append(text)
        self.size += len(text)
        if self.size > MAX_TEXT:
            raise _Full

    def render(self, value, depth: int) -> None:
        try:
            self._render(value, depth)
        except _Full:
            if depth:
                raise

    def masked(self, value) -> None:
        from .normalise import INT_PLACEHOLDER

        if value is None or isinstance(value, bool):
            self.emit(repr(value))
        elif isinstance(value, int):
            self.emit(INT_PLACEHOLDER)
        else:
            self.emit(repr(REDACTED))

    def _render(self, value, depth: int) -> None:
        if _value_type(value):
            self.emit(repr(value))
            return
        if isinstance(value, (str, bytes, bytearray, bool, int, float, complex)) or value is None:
            self.emit(_builtin_repr(value))
            return
        cls = type(value)
        kind = _container_kind(value, cls)
        if kind is None:
            if cls.__repr__ is object.__repr__:
                self.emit(object.__repr__(value))
            else:
                self.emit(self.own_repr(value))
            return
        if id(value) in self.path:
            self.emit("{...}" if isinstance(value, dict) else "[...]")
            return
        if depth >= MAX_REPR_DEPTH:
            self.emit("<deep>")
            return
        self.path.add(id(value))
        try:
            self._container(value, depth, kind)
        finally:
            self.path.discard(id(value))

    def own_repr(self, value) -> str:
        try:
            text = repr(value)
        except Exception:
            return f"<{type(value).__name__}>"
        if not isinstance(text, str):
            return f"<{type(value).__name__}>"
        return mask_text(str.__str__(text)[:MAX_TEXT], self.secret)

    def _mapping(self, items, depth: int) -> None:
        from .transport import _key

        self.emit("{")
        for index, (k, v) in enumerate(items):
            if index:
                self.emit(", ")
            self.render(k, depth + 1)
            self.emit(": ")
            if is_secret_key(_key(k), self.secret):
                self.masked(v)
            else:
                self.render(v, depth + 1)
        self.emit("}")

    def _pairs(self, items, depth: int) -> None:
        """``[(k, v), ...]``, each value masked by its key as in a dict."""
        from .transport import _key

        self.emit("[")
        for index, (k, v) in enumerate(items):
            if index:
                self.emit(", ")
            self.emit("(")
            self.render(k, depth + 1)
            self.emit(", ")
            if is_secret_key(_key(k), self.secret):
                self.masked(v)
            else:
                self.render(v, depth + 1)
            self.emit(")")
        self.emit("]")

    def _container(self, value, depth: int, kind: str) -> None:
        from .transport import _key

        name = type(value).__name__
        if kind == "dict":
            self._mapping(list(value.items()), depth)
            return
        if kind == "ordereddict":
            items = list(value.items())
            if not items:
                self.emit(f"{name}()")
                return
            self.emit(f"{name}(")
            if sys.version_info >= (3, 12):
                self._mapping(items, depth)
            else:
                self._pairs(items, depth)
            self.emit(")")
            return
        if kind == "defaultdict":
            self.emit(f"{name}(")
            self.render(value.default_factory, depth + 1)
            self.emit(", ")
            self._mapping(list(value.items()), depth)
            self.emit(")")
            return
        if kind == "deque":
            self.emit(f"{name}(")
            self._items(list(value), "[", "]", depth)
            if value.maxlen is not None:
                self.emit(f", maxlen={value.maxlen}")
            self.emit(")")
            return
        if kind == "values":
            # A value's key is in the mapping the view reads.
            self.emit(f"{name}([")
            for index, (k, v) in enumerate(list(value.mapping.items())):
                if index:
                    self.emit(", ")
                if is_secret_key(_key(k), self.secret):
                    self.masked(v)
                else:
                    self.render(v, depth + 1)
            self.emit("])")
            return
        if kind in ("keys", "items"):
            self.emit(f"{name}(")
            self._items(list(value), "[", "]", depth)
            self.emit(")")
            return
        if isinstance(value, BaseException):
            self.emit(type(value).__name__)
            self._items(value.args, "(", ")", depth, single_comma=False)
            return
        if isinstance(value, frozenset):
            if not value:
                self.emit("frozenset()")
                return
            self.emit("frozenset(")
            self._items(list(value), "{", "}", depth)
            self.emit(")")
            return
        if isinstance(value, set):
            if not value:
                self.emit("set()")
                return
            self._items(list(value), "{", "}", depth)
            return
        if isinstance(value, tuple):
            self._items(value, "(", ")", depth, single_comma=True)
            return
        self._items(value, "[", "]", depth)

    def _items(self, items, open_: str, close: str, depth: int, single_comma: bool = False) -> None:
        items = list(items)
        pair_secret = (
            len(items) == 2 and isinstance(items[0], str) and is_secret_key(items[0], self.secret)
        )
        self.emit(open_)
        for index, item in enumerate(items):
            if index:
                self.emit(", ")
            if pair_secret and index == 1:
                self.masked(item)
            else:
                self.render(item, depth + 1)
        if single_comma and len(items) == 1:
            self.emit(",")
        self.emit(close)


def _container_kind(value, cls) -> str | None:
    """Which walked container *value* is, or None: rendered by its own repr."""
    import collections

    if isinstance(value, collections.OrderedDict):
        return "ordereddict" if cls.__repr__ is collections.OrderedDict.__repr__ else None
    if isinstance(value, collections.defaultdict):
        return "defaultdict" if cls.__repr__ is collections.defaultdict.__repr__ else None
    if isinstance(value, collections.deque):
        return "deque" if cls.__repr__ is collections.deque.__repr__ else None
    for kind, view in _VIEWS:
        if isinstance(value, view):
            return kind if cls.__repr__ is view.__repr__ else None
    for kind, base in (
        ("dict", dict), ("list", list), ("tuple", tuple), ("set", set),
        ("frozenset", frozenset), ("exception", BaseException),
    ):
        if isinstance(value, base):
            return kind if cls.__repr__ is base.__repr__ else None
    return None


_VIEWS = (("keys", type({}.keys())), ("values", type({}.values())), ("items", type({}.items())))

#: A name a repr assigns a value to: ``name=`` (dotted too: ``obj.password=``)
#: or a quoted ``'name':``. Both at most 128 characters, so a scan is linear.
_TEXT_NAME = re.compile(
    r"""(?:(?<![\w.'"])(?P<name>[A-Za-z_][\w.-]{0,127})\s*=(?!=)|(?P<q>['"])(?P<qname>[^'"\\\n]{1,128})(?P=q)\s*:)\s*"""
)
_TEXT_INT = re.compile(r"-?\d+")


def mask_text(text: str, secret: frozenset | None = None) -> str:
    """*text* (an object's own repr) with the value after each
    ``name=`` or ``'name':`` whose name is a secret masked: an int as
    ``normalise.INT_PLACEHOLDER``, None/True/False kept, anything else
    ``'***'``. A value runs to the next ``,`` or space outside brackets and
    quotes, or to the bracket that closes around it; an unclosed quote masks
    the rest of the text."""
    from .normalise import INT_PLACEHOLDER

    if secret is None:
        secret = secret_names()
    out: list[str] = []
    pos = 0
    for match in _TEXT_NAME.finditer(text):
        if match.start() < pos:
            continue
        name = match.group("name") or match.group("qname")
        if not is_secret_key(name, secret):
            continue
        start = match.end()
        end = _value_end(text, start)
        value = text[start:end]
        if not value or value in ("None", "True", "False"):
            continue
        out.append(text[pos:start])
        out.append(INT_PLACEHOLDER if _TEXT_INT.fullmatch(value) else repr(REDACTED))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def _value_end(text: str, start: int) -> int:
    depth = 0
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in "([{<":
            depth += 1
        elif char in ")]}>":
            if not depth:
                break
            depth -= 1
        elif not depth and (char == "," or char.isspace()):
            break
        index += 1
    return index


def _builtin_repr(value) -> str:
    """The builtin ``repr`` of a scalar, never a subclass's override."""
    for base in (bool, int, float, complex, str, bytes, bytearray):
        if isinstance(value, base):
            return base.__repr__(value)
    return repr(value)


def _value_type(value) -> bool:
    import datetime
    import decimal
    import enum
    import ipaddress
    import pathlib
    import uuid

    return isinstance(
        value,
        (
            uuid.UUID, decimal.Decimal, datetime.date, datetime.time, datetime.timedelta,
            pathlib.PurePath, ipaddress._BaseAddress, ipaddress._BaseNetwork,
        ),
    ) or (isinstance(value, enum.Enum) and type(value).__repr__ is enum.Enum.__repr__)


__all__ = [
    "ALERTS_REDACT_FIELDS",
    "MAX_CONTEXT_VALUE",
    "REDACTED",
    "is_secret_key",
    "mask_text",
    "redact",
    "safe_repr",
    "safe_str",
    "secret_names",
]

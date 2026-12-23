"""Where a captured payload goes — and what happens when it cannot get there.

Topology, per the owner's ruling (2026-09-13): a microservice reports to the
alerts owner **by HTTP with a per-service API key**; a monolith calls the
store in process. Not the bus, in either case — the bus is the thing whose
failures this store is supposed to record, and a reporting path that dies
with it is a smoke detector wired to the burning fuse box.

So there are three layers, and each one exists because the one above it can
be unavailable:

1. **in-process** (owner mode) — a function call into ``services.record``.
2. **HTTP** (reporter mode) — ``POST {OWNER_URL}/alerts/api/v1/report`` with
   ``X-Service-Key``, one attempt per delivery.
3. **buffer + fallback** — when the owner cannot be reached, the payload is
   held in a bounded in-memory buffer and retried on the ``RETRY_BACKOFF``
   schedule (or with the next event); once the owner has been down for
   ``FALLBACK_AFTER_MINUTES``, the buffer is digested to the NOTIFY seam
   (Telegram by default), so a dead alert store is loud instead of silent.

Who calls this: the delivery worker (``_delivery``), never the caller of
``capture()`` — unless ``DELIVERY = "sync"``. The backoff is state on the
buffer ("no attempt before T"), not a sleep, so even the sync path never
waits out a schedule in a caller's thread.

The buffer is bounded and drops OLDEST first. A reporter that ran out of
memory holding alerts about an outage would be a second outage.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.request
from collections import deque

logger = logging.getLogger(__name__)

REPORT_PATH = "/alerts/api/v1/report"
SERVICE_KEY_HEADER = "X-Service-Key"


def resolve_mode() -> str:
    """``"owner"`` or ``"reporter"`` for this process.

    ``MODE="auto"`` (the default) means: reporter if an ``OWNER_URL`` is
    configured, owner otherwise. A monolith therefore configures nothing, and
    a microservice configures the two settings it obviously must have anyway.
    """
    from .conf import alerts_settings

    mode = (alerts_settings.MODE or "auto").lower()
    if mode in ("owner", "reporter"):
        return mode
    return "reporter" if alerts_settings.OWNER_URL else "owner"


class _Buffer:
    """Bounded FIFO of payloads waiting for an owner that is not answering,
    and the retry state of the current outage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque = deque()
        self._dropped = 0
        #: When the owner first failed in the current outage. None = healthy.
        self.down_since: float | None = None
        #: When the last fallback digest was sent, so it is not re-sent per event.
        self.last_fallback: float = 0.0
        #: Consecutive failed attempts; indexes RETRY_BACKOFF.
        self.failures = 0
        #: No attempt before this (``_delivery._clock`` time). 0 = any time.
        self.next_attempt_at: float = 0.0
        #: The HTTP status of the last failed attempt; None = nothing answered.
        self.last_status: int | None = None
        #: A request body limit learned from a 413 (bytes); 0 = none seen.
        self.max_bytes: int = 0

    def push(self, payload: dict, maximum: int) -> int:
        """Append; return how many of the oldest were dropped to fit."""
        dropped = 0
        with self._lock:
            self._items.append(payload)
            while len(self._items) > maximum:
                self._items.popleft()
                self._dropped += 1
                dropped += 1
        return dropped

    def count_dropped(self, count: int) -> None:
        """Drops that happened before the buffer (a full delivery queue)."""
        with self._lock:
            self._dropped += count

    def drain(self) -> list[dict]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            return items

    def peek(self) -> list[dict]:
        with self._lock:
            return list(self._items)

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def dropped(self) -> int:
        return self._dropped

    def reset(self) -> None:
        with self._lock:
            self._items.clear()
            self._dropped = 0
            self.down_since = None
            self.last_fallback = 0.0
            self.failures = 0
            self.next_attempt_at = 0.0
            self.last_status = None
            self.max_bytes = 0

    def after_fork(self) -> None:
        """A forked child: a fresh lock, and none of the parent's backlog."""
        self._lock = threading.Lock()
        self.reset()


buffer = _Buffer()

#: Serialises reporter deliveries, so the sync path and the worker never
#: interleave a drain and a re-buffer.
_report_lock = threading.Lock()


def send(payload: dict) -> bool:
    """Deliver one payload in the caller's thread (``DELIVERY = "sync"``).

    Returns whether it reached a store. Inside a backoff window a reporter
    only buffers it.
    """
    return deliver([payload], respect_backoff=True)


def deliver(payloads: list[dict], *, respect_backoff: bool) -> bool:
    """Route *payloads* to the store this process is configured for."""
    if resolve_mode() == "owner":
        return _store_locally(payloads)
    return _report(payloads, respect_backoff=respect_backoff)


def _store_locally(payloads: list[dict]) -> bool:
    from .conf import alerts_settings
    from .services import record

    # The ids were minted in this process: it is their source.
    source = alerts_settings.SERVICE or "unknown"
    ok = True
    for payload in payloads:
        try:
            record(**_as_record_kwargs(payload), source=source)
        except Exception:
            logger.warning("alerts: local store failed", exc_info=True)
            ok = False
    return ok


def _as_record_kwargs(payload: dict) -> dict:
    """The report wire shape, mapped onto ``services.record``'s signature.

    One place, used by the in-process path and by the HTTP endpoint, so the
    two can never diverge into two definitions of what an event is.
    """
    from django.utils.dateparse import parse_datetime

    occurred_at = payload.get("occurred_at")
    if isinstance(occurred_at, str):
        occurred_at = parse_datetime(occurred_at)
    return {
        "trace": payload.get("trace", "") or "",
        "message": payload.get("message", "") or "",
        "service": payload.get("service", "") or "",
        "level": payload.get("level", "error") or "error",
        "kind": payload.get("kind", "manual") or "manual",
        "environment": payload.get("environment", "production") or "production",
        "release": payload.get("release", "") or "",
        "context": payload.get("context") or {},
        "request_path": payload.get("request_path", "") or "",
        "trace_id": payload.get("trace_id", "") or "",
        "user_id": payload.get("user_id") or None,
        "occurrences": int(payload.get("occurrences", 1) or 1),
        "exc_class": payload.get("exc_class", "") or "",
        "occurred_at": occurred_at,
        "event_id": payload.get("event_id") or None,
    }


def _report(payloads: list[dict], *, respect_backoff: bool) -> bool:
    """Reporter mode: try the owner once, with everything the buffer holds.

    The batch goes up in chunks of the receiver's ``MAX_BATCH``; the first
    failed chunk stops the attempt and it and everything after it go back
    into the buffer, in order.
    """
    from ._delivery import _clock
    from .conf import alerts_settings
    from .serializers import MAX_BATCH

    maximum = int(alerts_settings.BUFFER_MAX)
    with _report_lock:
        _hold(payloads, maximum)
        if respect_backoff and _clock() < buffer.next_attempt_at:
            return False

        batch = buffer.drain()
        undelivered = _send(batch, MAX_BATCH)
        if not undelivered:
            _mark_up()
            return True

        for item in undelivered:
            buffer.push(item, maximum)
        _mark_down()
        _schedule_retry()
    _maybe_fallback()
    return False


def _send(batch: list[dict], chunk_size: int) -> list[dict]:
    """POST *batch* in chunks; return what is still undelivered, in order.

    The first failed chunk stops the attempt: it and everything after it are
    held, whatever the failure. A refusal of the request (any 4xx) is no
    proof of which event is bad — an outage that starts or ends mid-attempt,
    or one misconfigured replica, refuses healthy events too — so nothing is
    dropped on one. Only an answer that NAMES events is acted on per event:
    the ``refused_events`` of a 2xx are dropped (``_drop_refused``), its
    ``retry_events`` kept; a receiver that names none (0.5.2 and older) has
    delivered the whole chunk.
    """
    sent = 0
    kept: list[dict] = []
    limit = _batch_limit()
    while sent < len(batch):
        count, chunk = _next_chunk(batch, sent, chunk_size, limit)
        answer = _post(chunk)
        if not answer:
            if buffer.last_status == 413 and limit > MIN_BATCH_BYTES:
                # A body limit between us and the store: halve, remember it
                # for this process, and send the same events again, smaller.
                limit = max(MIN_BATCH_BYTES, min(limit, _body_bytes(chunk)) // 2)
                buffer.max_bytes = limit
                continue
            return kept + batch[sent:]
        if isinstance(answer, _Answer):
            kept += _settle(batch[sent:sent + count], answer)
        sent += count
    return kept


#: The smallest body a 413 halves the limit to. A request this small that is
#: still refused with 413 is held like any other refusal.
MIN_BATCH_BYTES = 8192
_BODY_OVERHEAD = len(b'{"events": []}')
_SEPARATOR = len(b", ")


def _batch_limit() -> int:
    from .conf import alerts_settings

    configured = max(MIN_BATCH_BYTES, int(alerts_settings.BATCH_MAX_BYTES or 0))
    learned = buffer.max_bytes
    return min(configured, learned) if learned else configured


def _event_bytes(event: dict) -> int:
    try:
        return len(json.dumps(event, allow_nan=False).encode("utf-8"))
    except Exception:
        return len(json.dumps(_safe_event(event), allow_nan=False).encode("utf-8"))


def _body_bytes(chunk: list[dict]) -> int:
    return _BODY_OVERHEAD + sum(_event_bytes(e) for e in chunk) + _SEPARATOR * max(0, len(chunk) - 1)


def _next_chunk(batch: list[dict], start: int, chunk_size: int, limit: int):
    """``(count, events)``: the events from *start* whose body fits *limit*
    bytes, at most *chunk_size* of them, at least one. An event that does
    not fit alone is sent as its ``fit_event`` copy."""
    events: list[dict] = []
    size = _BODY_OVERHEAD
    for event in batch[start:start + chunk_size]:
        cost = _event_bytes(event) + (_SEPARATOR if events else 0)
        if events and size + cost > limit:
            break
        if not events and size + cost > limit:
            return 1, [fit_event(event, limit - _BODY_OVERHEAD)]
        events.append(event)
        size += cost
    return len(events), events


def fit_event(event: dict, limit: int) -> dict:
    """A copy of *event* whose encoding is at most *limit* bytes, if it can be.

    The rule, in order, each step only while the event is still too big:
    the trace is cut to what the store keeps of it (``services.MAX_TRACE``,
    so nothing stored changes); the context is walked again under a halving
    character budget (keys, redaction and ``"<truncated>"`` markers kept);
    then the trace and the message are halved, head kept, marked
    ``"<truncated>"``. The ``event_id`` is untouched, so a re-delivery of the
    cut copy is still the same event. Never drops the event: what is left
    after the last step is sent as it is.
    """
    from .services import MAX_TRACE

    if _event_bytes(event) <= limit:
        return event
    event = dict(event)
    if len(event.get("trace") or "") > MAX_TRACE:
        event["trace"] = event["trace"][:MAX_TRACE]
    budget = JSON_SAFE_MAX_CHARS
    context = event.get("context") or {}
    while _event_bytes(event) > limit and budget > 64 and context:
        budget //= 2
        event["context"] = json_safe(context, max_chars=budget)
    for field in ("trace", "message"):
        while _event_bytes(event) > limit and len(event.get(field) or "") > 256:
            text = event[field]
            event[field] = text[: len(text) // 2] + TRUNCATED
    return event


def _settle(chunk: list[dict], answer: "_Answer") -> list[dict]:
    """Apply an addressed answer to the chunk it answers; return what to keep.

    Only ids that are in *chunk* count: an answer cannot drop anything else.
    """
    refused = {}
    kept = []
    for event in chunk:
        event_id = event.get("event_id")
        if event_id and event_id in answer.refused:
            refused[event_id] = answer.refused[event_id]
        elif event_id and event_id in answer.retry:
            kept.append(event)
    if refused:
        _drop_refused(refused)
    return kept


class _Answer:
    """What a 2xx said about individual events, by ``event_id``."""

    __slots__ = ("refused", "retry")

    def __init__(self, refused: dict | None = None, retry: set | None = None):
        self.refused = refused or {}
        self.retry = retry or set()


def _read_answer(response) -> _Answer:
    """The addressed part of a 2xx body; empty for any body that has none.

    A 0.5.2 receiver answers ``{accepted, ignored, unstorable}``: nothing is
    named, so nothing is dropped and the chunk is delivered.
    """
    try:
        body = json.loads(response.read() or b"{}")
    except Exception:
        return _Answer()
    if not isinstance(body, dict):
        return _Answer()

    def _named(key):
        entries = body.get(key)
        if not isinstance(entries, list):
            return {}
        named = {}
        for entry in entries:
            if isinstance(entry, dict) and entry.get("event_id"):
                named[str(entry["event_id"])] = str(entry.get("reason") or "unknown")
        return named

    return _Answer(refused=_named("refused_events"), retry=set(_named("retry_events")))


#: Seconds between two WARNINGs about refused events; the count is carried.
REFUSAL_WARNING_INTERVAL = 60.0
_refusal_warning = {"at": None, "count": 0, "reasons": {}}


def _drop_refused(refused: dict) -> None:
    """Count events the receiver refused by name, and warn, throttled."""
    from ._delivery import record_dropped

    by_reason: dict[str, int] = {}
    for reason in refused.values():
        by_reason[reason] = by_reason.get(reason, 0) + 1
    for reason, count in by_reason.items():
        record_dropped(f"refused_{reason}", count)

    state = _refusal_warning
    state["count"] += len(refused)
    for reason, count in by_reason.items():
        state["reasons"][reason] = state["reasons"].get(reason, 0) + count
    now = time.monotonic()
    if state["at"] is not None and now - state["at"] < REFUSAL_WARNING_INTERVAL:
        return
    logger.warning(
        "alerts: the alert store refused %d event(s) by id since the last warning "
        "(%s); dropped them, kept the rest",
        state["count"],
        ", ".join(f"{r}: {n}" for r, n in sorted(state["reasons"].items())),
    )
    state.update(at=now, count=0, reasons={})


def hold(payloads: list[dict]) -> None:
    """Keep *payloads* in the outage buffer without an attempt (a backoff
    window is open)."""
    from .conf import alerts_settings

    with _report_lock:
        _hold(payloads, int(alerts_settings.BUFFER_MAX))


def _hold(payloads: list[dict], maximum: int) -> None:
    from ._delivery import record_dropped

    dropped = 0
    for item in payloads:
        dropped += buffer.push(item, maximum)
    record_dropped("buffer_full", dropped)


#: How deep json_safe walks before a value becomes a marker.
JSON_SAFE_MAX_DEPTH = 32
#: How many values (containers and leaves) one copy holds; past it, the rest
#: of each container is one ``"<truncated>"`` entry.
JSON_SAFE_MAX_NODES = 2000
#: The longest string value kept; longer ends in ``"<truncated>"``. The store
#: keeps ``services.MAX_CONTEXT_VALUE`` (2000) of it anyway. A longer KEY is
#: not cut: its entry is dropped for one ``"<truncated>"``.
JSON_SAFE_MAX_STRING = 2000
#: The total characters of keys and strings one copy holds.
JSON_SAFE_MAX_CHARS = 256_000

TRUNCATED = "<truncated>"

#: Characters no receiver and no store accepts in text: NUL (DRF's CharField,
#: PostgreSQL text and jsonb) and lone surrogates (DRF's CharField, UTF-8).
_UNSAFE_TEXT = re.compile("[\x00\ud800-\udfff]")
_REPLACEMENT = "\ufffd"


def clean_text(text) -> str:
    """*text* as a plain ``str`` with NULs and lone surrogates replaced."""
    text = str.__str__(text) if isinstance(text, str) else str(text)
    return _UNSAFE_TEXT.sub(_REPLACEMENT, text)


#: Ints wider than this many bits travel as text: CPython refuses to turn an
#: int of more than 4300 digits into a string, so ``json.dumps`` would raise
#: and the batch would be held for ever.
MAX_INT_BITS = 4096


def bounded_int(number: int):
    """*number* as a plain int, or ``"<int of N bits>"`` when it is too wide."""
    if isinstance(number, bool):
        return number
    bits = number.bit_length()
    return int(number) if bits <= MAX_INT_BITS else f"<int of {bits} bits>"


def finite(number: float):
    """A float JSON can carry: a non-finite one as ``"NaN"`` / ``"Infinity"``
    / ``"-Infinity"`` (strict JSON has no literal for them)."""
    number = float(number)
    if math.isfinite(number):
        return number
    if math.isnan(number):
        return "NaN"
    return "Infinity" if number > 0 else "-Infinity"


def json_safe(value, *, max_chars: int | None = None):
    """A JSON-encodable, bounded deep copy of *value*, walked, never flattened.

    Walked (keys kept): every ``collections.abc.Mapping`` (dict, mapping
    proxies, request headers, ChainMap, environ-like objects), dataclass
    instances, namedtuples and pydantic-shaped models (their fields as keys);
    lists, tuples, sets and frozensets become lists. Keys become plain
    ``str`` (see ``_key``). A container already on the current path is
    ``"<cycle>"``, one past ``JSON_SAFE_MAX_DEPTH`` is ``"<deep>"``.

    Leaves: str/int/float/bool/None as they are; uuid, Decimal, date/time,
    Path, bytes and classes as a bounded text; any OTHER object as its type
    name only (``"<Foo>"``), because its ``repr`` can carry a secret no key
    name points at. Iterators and generators are leaves and are not consumed.

    Bounded by ``JSON_SAFE_MAX_NODES`` / ``_STRING`` / ``_CHARS`` (or
    *max_chars*, when smaller) with a visible ``"<truncated>"``. Keys
    survive, which is what lets the store redact by key name. Never raises.
    """
    return _Walker(max_chars).walk(value, 0)


class _Walker:
    def __init__(self, max_chars: int | None = None) -> None:
        self.nodes = 0
        self.chars = 0
        self.max_chars = JSON_SAFE_MAX_CHARS if max_chars is None else min(max_chars, JSON_SAFE_MAX_CHARS)
        self.path: set[int] = set()

    def _text(self, text: str) -> str:
        text = clean_text(text)
        room = max(0, min(JSON_SAFE_MAX_STRING, self.max_chars - self.chars))
        if len(text) > room:
            text = text[:room] + TRUNCATED
        self.chars += len(text)
        return text

    def walk(self, value, depth: int):
        self.nodes += 1
        if isinstance(value, float):
            return finite(value)
        if isinstance(value, int):
            return bounded_int(value)
        if value is None:
            return value
        if isinstance(value, str):
            return self._text(value)
        items = _fields(value)
        if items is None and not isinstance(value, (list, tuple, set, frozenset)):
            return self._text(_leaf(value))
        marker = id(value)
        if marker in self.path:
            return "<cycle>"
        if depth >= JSON_SAFE_MAX_DEPTH:
            return "<deep>"
        self.path.add(marker)
        try:
            if items is not None:
                return self._mapping(items, depth)
            return self._sequence(value, depth)
        finally:
            self.path.discard(marker)

    def _room(self) -> int:
        return max(0, JSON_SAFE_MAX_NODES - self.nodes)

    def _mapping(self, items, depth: int) -> dict:
        try:
            pairs = list(_islice(items, self._room() + 1))
        except Exception:
            return {TRUNCATED: "<unreadable>"}
        out = {}
        for k, v in pairs:
            key = clean_text(_key(k))
            if self._room() <= 0 or self.chars + len(key) >= self.max_chars:
                self._mark(out)
                break
            if len(key) > JSON_SAFE_MAX_STRING:
                # A cut key could lose the segment redaction matches on: the
                # value is dropped rather than kept under a shortened name.
                self._mark(out)
                continue
            self.chars += len(key)
            out[key] = self.walk(v, depth + 1)
        return out

    def _mark(self, out: dict) -> None:
        if TRUNCATED not in out:
            self.nodes += 1
            out[TRUNCATED] = TRUNCATED

    def _sequence(self, value, depth: int) -> list:
        try:
            values = list(_islice(value, self._room() + 1))
        except Exception:
            return [TRUNCATED]
        out = []
        for v in values:
            if self._room() <= 0 or self.chars >= self.max_chars:
                self.nodes += 1
                out.append(TRUNCATED)
                break
            out.append(self.walk(v, depth + 1))
        return out


def _islice(iterable, n: int):
    from itertools import islice

    return islice(iterable, n)


def _fields(value):
    """``(key, value)`` pairs of a keyed container, or None for anything else."""
    from collections.abc import Mapping

    try:
        if isinstance(value, Mapping):
            return value.items()
        if isinstance(value, tuple) and isinstance(getattr(type(value), "_fields", None), tuple):
            return zip(type(value)._fields, value)
        if isinstance(value, type):
            return None
        import dataclasses

        if dataclasses.is_dataclass(value):
            return ((f.name, getattr(value, f.name, None)) for f in dataclasses.fields(value))
        declared = getattr(type(value), "model_fields", None) or getattr(type(value), "__fields__", None)
        if isinstance(declared, Mapping):
            return ((name, getattr(value, name, None)) for name in list(declared))
    except Exception:
        return None
    return None


def _key(key) -> str:
    """A key as a plain ``str``, spelled the way a human reads it.

    A str subclass is its own characters (not its ``__str__``). An Enum is its
    value when that is a string equal to its name (``"password"``), otherwise
    ``"Cls.NAME=value"`` for a string value and ``"Cls.NAME"`` for any other,
    so the store's redaction sees both the name and the value as segments.
    Anything else is ``str(key)``.
    """
    import enum

    try:
        if isinstance(key, enum.Enum):
            label = f"{type(key).__name__}.{key.name}"
            if isinstance(key.value, str):
                value = str.__str__(key.value)
                return value if value.lower() == str(key.name).lower() else f"{label}={value}"
            return label
        if isinstance(key, str):
            return str.__str__(key)
        return str(key)
    except Exception:
        return f"<{type(key).__name__}>"


def _leaf(value) -> str:
    import datetime
    import decimal
    import enum
    import ipaddress
    import pathlib
    import uuid

    try:
        from django.utils.functional import Promise
    except Exception:  # pragma: no cover - Django is a dependency
        Promise = ()
    try:
        if Promise and isinstance(value, Promise):
            return str(value)
        if isinstance(value, (ipaddress._BaseAddress, ipaddress._BaseNetwork)):
            return str(value)
        if isinstance(value, enum.Enum):
            return f"{type(value).__name__}.{value.name}"
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, (uuid.UUID, decimal.Decimal, datetime.timedelta, pathlib.PurePath)):
            return str(value)
        if isinstance(value, (bytes, bytearray)):
            return repr(bytes(value[:JSON_SAFE_MAX_STRING]))
        if isinstance(value, (complex, range)):
            return repr(value)
        if isinstance(value, type):
            return type.__repr__(value)
    except Exception:
        pass
    return f"<{type(value).__name__}>"


def _encode(batch: list[dict]) -> bytes:
    """The ``POST /report`` body. Strict JSON (``allow_nan=False``): the
    receiver's parser refuses ``NaN``/``Infinity`` for the whole batch."""
    try:
        return json.dumps({"events": batch}, allow_nan=False).encode("utf-8")
    except Exception:
        # One event json cannot encode must not cost the others drained with
        # it: sanitise per event and send them all. Per field, so the copy's
        # budget never cuts a trace or a message.
        return json.dumps(
            {"events": [_safe_event(event) for event in batch]}, allow_nan=False
        ).encode("utf-8")


def _safe_event(event) -> dict:
    if not isinstance(event, dict):
        return json_safe(event)
    return {clean_text(_key(k)): _safe_field(v) for k, v in event.items()}


def _safe_field(value):
    if isinstance(value, float):
        return finite(value)
    if isinstance(value, int):
        return bounded_int(value)
    if value is None:
        return value
    if isinstance(value, str):
        return clean_text(value)
    return json_safe(value)


#: ``ReportEventSerializer`` fields that are text, and the ones of them that
#: may not be blank (with the default the store would use).
_TEXT_FIELDS = (
    "message", "trace", "service", "release", "request_path", "trace_id", "exc_class",
)
_VOCABULARY_DEFAULTS = {"level": "error", "kind": "manual", "environment": "production"}


def wire_event(payload: dict) -> dict:
    """*payload* made acceptable to the receiver's ``ReportEventSerializer``
    and to the store, field by field — so a locally produced event can never
    be the one that gets a batch refused.

    Text fields: plain ``str``, NULs and lone surrogates replaced (lengths are
    the store's to fit, deliberately unbounded on the wire); a number or a
    bool is its text, any other value (a dict, a list) its type name
    (``"<dict>"``), never its ``repr`` — a repr carries what redaction, which
    reads keys only in ``context``, cannot see. ``level`` /
    ``kind`` / ``environment``: non-blank, else the store's default.
    ``user_id`` and ``event_id``: a uuid string or None (a host whose user
    ids are integers has no uuid to link; an event without an id is stored
    without the duplicate check, as before). ``occurrences``: an int in
    ``[1, services.MAX_OCCURRENCES]``. ``context`` is the
    caller's: ``capture()`` hands it over already walked by ``json_safe``
    (finite numbers, clean text, bounded).
    """
    import uuid

    event = dict(payload)
    for name in _TEXT_FIELDS:
        if name in event:
            event[name] = _as_text(event[name])
    for name, default in _VOCABULARY_DEFAULTS.items():
        value = _as_text(event.get(name) or "")
        event[name] = value if value.strip() else default
    for name in ("user_id", "event_id"):
        value = event.get(name)
        if value is not None:
            try:
                event[name] = str(uuid.UUID(str(value)))
            except (ValueError, TypeError, AttributeError):
                event[name] = None
    from .services import clamp_occurrences

    event["occurrences"] = clamp_occurrences(event.get("occurrences", 1) or 1)
    return event


def _as_text(value) -> str:
    """A wire text field: str, number or bool as text; None as ""; anything
    else as its type name."""
    if value is None:
        return ""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return clean_text(str(bounded_int(value)))
    if isinstance(value, float):
        return str(finite(value))
    return f"<{type(value).__name__}>"


def _post(batch: list[dict]) -> "_Answer | bool":
    """POST the batch to the owner, once. Never raises, never sleeps.

    The receiver's addressed answer on a 2xx (``_read_answer``), False on a
    failure (``True`` from a replacement means delivered, nothing named). On a failure, records how the owner answered
    (``buffer.last_status``: the HTTP status, or None when nothing answered)
    for the fallback digest.
    """
    from .conf import alerts_settings

    url = (alerts_settings.OWNER_URL or "").rstrip("/") + REPORT_PATH
    key = alerts_settings.SERVICE_KEY or ""
    if not alerts_settings.OWNER_URL or not key:
        # A reporter with no address or no key is a misconfiguration the
        # system check reports at boot; here it is simply "cannot deliver",
        # which is what sends the payload to the buffer and then to Telegram.
        return False

    buffer.last_status = None
    try:
        request = urllib.request.Request(
            url,
            data=_encode(batch),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                SERVICE_KEY_HEADER: key,
            },
        )
        timeout = float(alerts_settings.TIMEOUT_SECONDS)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if 200 <= response.status < 300:
                return _read_answer(response)
            buffer.last_status = response.status
            logger.warning("alerts: owner answered %s", response.status)
    except urllib.error.HTTPError as exc:
        buffer.last_status = exc.code
        # A refusal will not become right by being repeated: the batch waits
        # in the buffer on the backoff schedule and reaches the fallback,
        # which makes the misconfiguration visible instead of a retry storm.
        if 400 <= exc.code < 500:
            logger.warning("alerts: owner refused the report (%s)", exc.code)
        else:
            logger.warning("alerts: owner error %s", exc.code)
    except Exception as exc:
        logger.warning("alerts: owner unreachable (%s)", exc)
    return False


def _schedule_retry() -> None:
    """After a failure: no attempt before the next step of RETRY_BACKOFF.

    The last step repeats for as long as the outage lasts. An empty schedule
    means no timer: the held events go up with the next event or flush.
    """
    from ._delivery import _clock
    from .conf import alerts_settings

    backoff = [float(step) for step in (alerts_settings.RETRY_BACKOFF or [])]
    buffer.failures += 1
    if not backoff:
        buffer.next_attempt_at = 0.0
        return
    step = backoff[min(buffer.failures - 1, len(backoff) - 1)]
    buffer.next_attempt_at = _clock() + step


def retry_timer_armed() -> bool:
    """Whether held events are due for a retry on the clock alone."""
    from .conf import alerts_settings

    return bool(alerts_settings.RETRY_BACKOFF) and buffer.failures > 0


def _mark_up() -> None:
    buffer.down_since = None
    buffer.last_fallback = 0.0
    buffer.failures = 0
    buffer.next_attempt_at = 0.0
    buffer.last_status = None


def _mark_down() -> None:
    if buffer.down_since is None:
        buffer.down_since = time.monotonic()


def _maybe_fallback() -> None:
    """Digest the buffer to the NOTIFY seam once the owner has been down long enough.

    Not on the first failure: a restart or a deploy is a few seconds of
    unreachable owner, and a channel that shouts through every deploy is a
    channel people mute. ``FALLBACK_AFTER_MINUTES`` is how long silence is
    allowed to be normal.
    """
    from .conf import alerts_settings
    from .fallback import notify

    if buffer.down_since is None:
        return
    after = float(alerts_settings.FALLBACK_AFTER_MINUTES) * 60
    now = time.monotonic()
    if now - buffer.down_since < after:
        return
    if buffer.last_fallback and now - buffer.last_fallback < after:
        return

    items = buffer.peek()
    if not items:
        return
    buffer.last_fallback = now
    service = alerts_settings.SERVICE or "a service"
    status = buffer.last_status
    if status is None:
        cause = "cannot reach the alert store"
    elif status < 500:
        # The store WAS reached: a broken ALLOWED_HOSTS, a key, a proxy.
        cause = f"the alert store refuses the batch (HTTP {status})"
    else:
        cause = f"the alert store fails (HTTP {status})"
    subject = (
        f"alerts: {service}: {cause} ({len(items)} event(s) buffered"
        + (f", {buffer.dropped} dropped" if buffer.dropped else "")
        + ")"
    )
    lines = [subject, ""]
    for item in items[-10:]:
        lines.append(
            f"[{item.get('level')}] {item.get('service')}: "
            f"{(item.get('message') or '')[:200]}"
        )
    notify(subject, "\n".join(lines))


def reset() -> None:
    """Stop the delivery worker, forget the queue, the buffer and the outage
    clock. For tests and worker reload."""
    from ._delivery import stop

    stop()
    buffer.reset()
    _refusal_warning.update(at=None, count=0, reasons={})


def _after_fork_in_child() -> None:
    global _report_lock
    _report_lock = threading.Lock()
    buffer.after_fork()
    _refusal_warning.update(at=None, count=0, reasons={})


__all__ = [
    "send",
    "deliver",
    "resolve_mode",
    "buffer",
    "reset",
    "REPORT_PATH",
    "SERVICE_KEY_HEADER",
]

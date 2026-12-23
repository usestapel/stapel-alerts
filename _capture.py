"""The one call every input and every library makes.

    from stapel_alerts import capture

    capture(exc)                                    # an exception
    capture("STT provider exhausted", level="error", context={"provider": "x"})

Where it goes is a deployment question this module answers, not a caller
question: :func:`capture` builds the payload and hands it to the process's
delivery worker (``_delivery``), which passes it to the transport the process
is configured for — the local store when this process is the alerts owner,
HTTP-with-a-service-key when it is a reporter. A library calling ``capture``
does not learn the topology, which is what makes the same call correct in a
monolith and in a microservice.

Three invariants:

* **it never blocks on delivery.** The hand-off is a bounded, non-blocking
  append; an unreachable owner costs the caller nothing.

* **it never raises.** Every caller is on a failure path. An alert store that
  turns a handled failure into an unhandled one has made the outage worse, and
  the library would be removed after the first time it did.
* **it is rate limited per fingerprint.** A loop that fails ten thousand times
  a minute must not become ten thousand rows or ten thousand HTTP calls. What
  the limiter drops is counted and carried on the next accepted event's
  ``occurrences``, so the issue's ``count`` stays true.
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from datetime import datetime, timezone

from . import normalise as norm
from .ignore import is_ignored

logger = logging.getLogger(__name__)

#: Set while this thread is inside capture(), so a failure in the alert path
#: that logs cannot be captured as an alert and recurse.
_reentrant = threading.local()


class _RateLimiter:
    """Per-fingerprint token window, with the suppressed count kept.

    Process-local on purpose: a reporter cannot reach a shared counter when
    the thing that is broken may be the network, and coordinating a limiter
    across processes to save rows in a table that is already capped would be
    machinery bought with the wrong currency.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # fingerprint -> [window_start, accepted_in_window, suppressed_since]
        self._state: dict[str, list] = {}

    def check(self, fingerprint: str, limit: int, window: float) -> tuple[bool, int]:
        """``(allowed, occurrences_this_event_stands_for)``.

        On an allowed event the suppressed backlog is folded into the return
        value and cleared: one row, honest count.
        """
        now = time.monotonic()
        with self._lock:
            state = self._state.get(fingerprint)
            if state is None or now - state[0] >= window:
                self._state[fingerprint] = [now, 1, 0]
                carried = state[2] if state else 0
                return True, 1 + carried
            if state[1] < limit:
                state[1] += 1
                carried = state[2]
                state[2] = 0
                return True, 1 + carried
            state[2] += 1
            return False, 0

    def reset(self) -> None:
        with self._lock:
            self._state.clear()

    def after_fork(self) -> None:
        """A forked child must not inherit a lock held by a parent thread."""
        self._lock = threading.Lock()


_limiter = _RateLimiter()


def reset_rate_limit() -> None:
    """Drop the limiter's state. For tests and for a reloaded worker."""
    _limiter.reset()


def _trace_of(exc: BaseException) -> str:
    return "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )


def capture(
    exc_or_message,
    *,
    level: str = "error",
    kind: str = "manual",
    context: dict | None = None,
    service: str | None = None,
    request_path: str = "",
    trace_id: str = "",
    user_id=None,
    exc_info=None,
) -> bool:
    """Record one occurrence. Returns whether it was accepted (not dropped).

    ``exc_or_message`` is an exception instance (its traceback is formatted)
    or a string. ``exc_info`` is the ``sys.exc_info()`` tuple when the caller
    has one and no exception object — the shape a logging handler is handed.
    """
    if getattr(_reentrant, "busy", False):
        return False
    _reentrant.busy = True
    try:
        return _capture(
            exc_or_message,
            level=level,
            kind=kind,
            context=context,
            service=service,
            request_path=request_path,
            trace_id=trace_id,
            user_id=user_id,
            exc_info=exc_info,
        )
    except Exception:
        # Deliberately swallowed and logged at WARNING on this module's own
        # logger, which the handler excludes by default. The alternative is an
        # alert library that can take down the service it is watching.
        logger.warning("alerts: capture failed", exc_info=True)
        return False
    finally:
        _reentrant.busy = False


def _capture(
    exc_or_message,
    *,
    level,
    kind,
    context,
    service,
    request_path,
    trace_id,
    user_id,
    exc_info,
) -> bool:
    from . import redaction
    from .conf import alerts_settings
    from .transport import clean_text, json_safe, wire_event

    carried = None
    if isinstance(exc_or_message, BaseException):
        trace = _safe_trace(exc_or_message)
        message = f"{type(exc_or_message).__name__}: {_exc_text(exc_or_message)}"
        exc_class = type(exc_or_message).__name__
    else:
        message, carried = _message_of(exc_or_message)
        if exc_info and exc_info[0] is not None:
            trace = _safe_trace(exc_info[1]) if exc_info[1] is not None else ""
            exc_class = exc_info[0].__name__
        else:
            trace = ""
            exc_class = ""
    if carried is not None:
        context = {**(context or {})} if isinstance(context, dict) else {}
        context.setdefault("message", carried)

    # Before anything hashes or encodes them: a lone surrogate makes the
    # fingerprint raise, and capture() would drop the alert.
    message = clean_text(message)
    trace = clean_text(trace)

    # The source. Filtering here is what keeps a port scan or a migration's
    # permission chatter from costing an HTTP request per occurrence — the
    # store filters too (services.record), but only this end saves the call.
    # The logger name is folded in so a host can silence a noisy logger with
    # the same setting.
    logger_name = (context or {}).get("logger", "") if isinstance(context, dict) else ""
    if is_ignored(
        message, exc_class=exc_class, logger_name=logger_name if isinstance(logger_name, str) else ""
    ):
        return False

    service = service or alerts_settings.SERVICE or "unknown"
    fingerprint = norm.fingerprint(
        trace or message, service=service, exc_class=exc_class, message=message
    )

    allowed, occurrences = _limiter.check(
        fingerprint,
        int(alerts_settings.RATE_LIMIT),
        float(alerts_settings.RATE_LIMIT_WINDOW_SECONDS),
    )
    if not allowed:
        return False

    if not trace_id:
        trace_id = _current_trace_id()

    payload = {
        # Minted once, here: the queue, the outage buffer and every
        # re-delivery carry it, and the store keeps one row per id.
        "event_id": str(uuid.uuid4()),
        "trace": trace,
        "message": message,
        "service": service,
        "level": level,
        "kind": kind,
        "environment": alerts_settings.ENVIRONMENT,
        "release": alerts_settings.RELEASE,
        # A JSON-safe deep copy, taken now: the payload is delivered later,
        # and a caller that keeps using its dict must not rewrite the alert.
        # Redacted on that copy, before it is queued, so a secret never
        # leaves this process in clear; the store redacts again.
        "context": redaction.redact(json_safe(context or {}), bounded=False),
        "request_path": request_path,
        "trace_id": trace_id,
        "user_id": _user_id_text(user_id),
        "occurrences": occurrences,
        "exc_class": exc_class,
        # Set here, not on arrival: a queued or buffered event keeps the time
        # it happened, and the difference says how long the store was blind.
        "occurred_at": datetime.now(timezone.utc).isoformat(),
    }
    payload = wire_event(payload)
    if str(alerts_settings.DELIVERY or "async").lower() == "sync":
        from .transport import send

        send(payload)
        return True
    from ._delivery import enqueue

    return enqueue(payload)


#: Values whose ``str`` is their own text, never a container's repr.
_SCALARS = (str, int, float, bool)


def _message_of(value) -> tuple[str, object]:
    """``(message, carried)`` for a non-exception ``capture()`` argument.

    A str, a number or a lazy translation is its text. A container (a dict,
    a list, a dataclass, ...) is never stringified — its ``str`` is its
    repr, which carries keys and values past redaction: the message is its
    type name (``"<dict>"``) and the walked copy is *carried* into the
    context under ``"message"``, where the key-name rule redacts it. Any
    other object is its type name.
    """
    from .transport import _fields, json_safe

    if value is None:
        return "", None
    if isinstance(value, str):
        return str.__str__(value), None
    if isinstance(value, bool):
        return str(bool(value)), None
    if isinstance(value, int):
        return int.__repr__(value), None
    if isinstance(value, float):
        return float.__repr__(value), None
    try:
        from django.utils.functional import Promise

        if isinstance(value, Promise):
            return str(value), None
    except Exception:  # pragma: no cover - Django is a dependency
        pass
    if _fields(value) is not None or isinstance(value, (list, tuple, set, frozenset)):
        return f"<{type(value).__name__}>", json_safe(value)
    return f"<{type(value).__name__}>", None


def _exc_text(exc: BaseException) -> str:
    """The exception's own text, unless the default ``__str__`` would print a
    container argument (``ValueError({"password": ...})``): then each such
    argument is its walked, redacted copy as JSON, the rest as they are.

    An exception class with its own ``__str__`` keeps it: that text is the
    author's message, as every error tracker sends it, and redaction (key
    names in ``context``) does not read it.
    """
    try:
        if type(exc).__str__ is not BaseException.__str__ or not _container_args(exc):
            return str(exc)
        import json

        from . import redaction
        from .transport import json_safe

        parts = [
            json.dumps(redaction.redact(json_safe(arg), bounded=False), ensure_ascii=False)
            if not isinstance(arg, _SCALARS + (type(None),))
            else str(arg)
            for arg in exc.args
        ]
        return parts[0] if len(parts) == 1 else "(" + ", ".join(parts) + ")"
    except Exception:
        return f"<{type(exc).__name__}>"


def _container_args(exc: BaseException) -> bool:
    return any(not isinstance(arg, _SCALARS + (type(None),)) for arg in getattr(exc, "args", ()))


def _safe_trace(exc: BaseException) -> str:
    """The formatted traceback, with the text of every exception in the chain
    whose arguments are containers replaced by ``_exc_text``."""
    trace = _trace_of(exc)
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__str__ is BaseException.__str__ and _container_args(current):
            raw = "".join(traceback.format_exception_only(current))
            safe = raw.replace(": " + str(current), ": " + _exc_text(current), 1)
            trace = trace.replace(raw, safe)
        current = current.__cause__ or current.__context__
    return trace


def _user_id_text(user_id):
    if user_id is None or user_id == "":
        return None
    if isinstance(user_id, (str, int, uuid.UUID)) and not isinstance(user_id, bool):
        return str(user_id)
    return None


def _current_trace_id() -> str:
    """The in-flight trace id, when the host runs core's trace context.

    Correlation is the difference between "something 500'd" and "this request
    500'd", and it costs one lookup that cannot fail.
    """
    try:
        from stapel_core.observability import trace_ids

        return trace_ids().get("trace_id", "") or ""
    except Exception:
        return ""


def flush(timeout: float = 2.0) -> bool:
    """Wait at most *timeout* seconds for what was captured to be delivered.

    True when everything reached a store. See ``_delivery.flush``.
    """
    from ._delivery import flush as _flush

    return _flush(timeout)


__all__ = ["capture", "flush", "reset_rate_limit"]

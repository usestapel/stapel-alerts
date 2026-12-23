"""Ingest: turning an occurrence into a row in the tracker.

One entry point, :func:`record`, used by every input and by the HTTP report
endpoint. It does four things, in this order and for these reasons:

1. **Normalise and fingerprint** the trace (``normalise``). Everything below
   is about the fingerprint, never the raw text.
2. **Find the issue.** The fingerprint is the fast path — an exact hit is a
   single indexed lookup. Only on a miss does the similarity search run, over
   a bounded window of recent open issues of the same service and exception
   class; it is on the failure path, so it may not be a table scan.
3. **Flip the status if the evidence says so.** A ``fixed`` issue receiving a
   new event becomes ``regressed``, with ``regressed_at`` stamped. The store
   decides this; a caller cannot assert it.
4. **Write the event, cap the events, move the counters.**

Nothing here raises at the caller. Every input is on a failure path already,
and an alert store that turns a handled 500 into an unhandled one has made
the outage worse.
"""
from __future__ import annotations

import logging
import re

from django.db import transaction
from django.utils import timezone

from . import bounds
from . import normalise as norm
from .ignore import is_ignored
from .models import ErrorEvent, EventKind, Issue, IssueStatus, Level

logger = logging.getLogger(__name__)

#: Context values are truncated to this before storage. A trace with a 4 MB
#: serialized payload attached is not more diagnostic than one with 2 kB of
#: it, and the store must not become the biggest table in the database.
MAX_CONTEXT_VALUE = 2000
MAX_TRACE = 60000

#: The two facts this module puts on the comm bus. Schemas live in
#: ``schemas/emits/`` and are registered by core's ``autoload_schemas()``.
#:
#: Only these two. An event per OCCURRENCE would be the bus carrying the
#: traffic of a failing loop — ten thousand deliveries about one bug — and a
#: subscriber would have to rebuild the grouping this module already did.
#: What a host wants to know is "a new bug exists" and "a closed bug is back",
#: which are the same two thresholds the notification path uses.
EVENT_ISSUE_OPENED = "alerts.issue.opened"
EVENT_ISSUE_REGRESSED = "alerts.issue.regressed"


def redact(context: dict | None) -> dict:
    """Strip secret-bearing keys out of *context* before it is stored.

    The key list is core's (``STAPEL_OBSERVABILITY["REDACT_FIELDS"]``), read
    at call time — a host that adds its own secret field name gets it honoured
    here without this module knowing the name. Every mapping is walked (any
    ``collections.abc.Mapping``, keys made plain strings as in
    ``transport.json_safe``), lists and tuples too, to a depth of four; a
    two-item list whose first item is a secret key name (``request.META.items()``)
    has its second item redacted. Matching is ``is_secret_key``.
    """
    if not context:
        return {}
    secret = secret_names()
    from collections.abc import Mapping

    from .transport import _key

    def _walk(value, depth=0):
        if depth > 4:
            return "<deep>"
        if isinstance(value, Mapping):
            out = {}
            for k, v in list(value.items()):
                name = _key(k)
                out[name] = "***" if is_secret_key(name, secret) else _walk(v, depth + 1)
            return out
        if isinstance(value, (list, tuple)):
            if len(value) == 2 and isinstance(value[0], str) and is_secret_key(value[0], secret):
                return [_walk(value[0], depth + 1), "***"]
            return [_walk(v, depth + 1) for v in value[:50]]
        if isinstance(value, str):
            return str.__str__(value)[:MAX_CONTEXT_VALUE]
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return f"<{type(value).__name__}>"

    return _walk(context)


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
    treating ``-`` as ``_`` and a camelCase boundary as ``_`` too, applied to the whole key and to each segment of
    it, where segments are split on any character other than a letter, digit,
    ``_`` or ``-``; a segment with Django's ``HTTP_`` header prefix also
    matches without it. ``password_hint`` and ``passwords`` do not match
    ``password``.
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


def _candidates(service: str, exc_class: str, limit: int):
    """Recent OPEN issues this trace could belong to.

    Narrowed by service and exception class before similarity is computed:
    a ``ForeignKeyViolation`` is never the same issue as a ``TimeoutError``
    however alike their frames read, and comparing across services would merge
    two bugs that are fixed and deployed separately.
    """
    qs = Issue.objects.filter(service=service).exclude(status=IssueStatus.MUTED)
    if exc_class:
        qs = qs.filter(exception_class=exc_class)
    return list(qs.order_by("-last_seen")[:limit])


def find_issue(
    *,
    fingerprint: str,
    service: str,
    exc_class: str,
    frames: list[str],
) -> Issue | None:
    """The issue this occurrence belongs to, by fingerprint then by similarity."""
    from .conf import alerts_settings

    exact = Issue.objects.filter(fingerprint=fingerprint).first()
    if exact is not None:
        return exact

    threshold = float(alerts_settings.SIMILARITY_THRESHOLD)
    limit = int(alerts_settings.SIMILARITY_CANDIDATES)
    best, best_score = None, 0.0
    for issue in _candidates(service, exc_class, limit):
        existing = issue.frames()
        if not norm.should_group(frames, existing, threshold=threshold):
            continue
        score = norm.similarity(frames, existing)
        if score > best_score:
            best, best_score = issue, score
    return best


@transaction.atomic
def record(
    *,
    trace: str = "",
    message: str = "",
    service: str = "",
    level: str = Level.ERROR,
    kind: str = EventKind.EXCEPTION,
    environment: str = "production",
    release: str = "",
    context: dict | None = None,
    request_path: str = "",
    trace_id: str = "",
    user_id=None,
    occurrences: int = 1,
    occurred_at=None,
    exc_class: str = "",
) -> ErrorEvent | None:
    """Store one occurrence. Returns the written :class:`ErrorEvent`, or ``None``.

    ``None`` means the occurrence matched the ignore set (:mod:`stapel_alerts.ignore`)
    and was deliberately not stored. It is not an error and callers must not
    treat it as one: a report carrying only ignored events is a report that
    was understood and accepted.

    Creates or updates the :class:`Issue` it belongs to as a side effect —
    which is the whole point: the tracker is maintained BY the ingest, never
    by a human keeping it in step.
    """
    from .conf import alerts_settings

    now = timezone.now()
    occurred_at = occurred_at or now
    trace = (trace or "")[:MAX_TRACE]
    exc_class = exc_class or norm.exception_class(trace)

    # The door. A reporter running an older release still sends the fleet's
    # framework chatter and the internet's port scans, so the store drops them
    # here as well as at the source — the one filter that does not depend on
    # every container having been redeployed.
    if is_ignored(message or trace, exc_class=exc_class):
        return None

    # ── Everything below is untrusted text from another process ──────────
    #
    # `service` and `exc_class` are fitted BEFORE the fingerprint is taken,
    # not after, and that order is the whole of requirement 2: the fingerprint
    # must be computed over exactly the values that will be stored. Fit them
    # afterwards and two occurrences of one bug would hash the same but be
    # looked up by `_candidates` against a column holding something else.
    # Truncation is deterministic, so two identical errors still truncate
    # identically and still group — which is the property that had to hold.
    service = bounds.fit(Issue, "service", service)
    exc_class = bounds.fit(Issue, "exception_class", exc_class)
    environment = bounds.fit(Issue, "environment", environment)
    release = bounds.fit(ErrorEvent, "release", release)
    # Vocabularies, not prose: a level that is not a level falls back to the
    # column's own default rather than being cut into nonsense.
    level = bounds.choice_or_default(Issue, "level", level)
    kind = bounds.choice_or_default(Issue, "kind", kind)

    frames = norm.normalise_trace(trace) if trace else [norm.normalise_line(message)]
    fingerprint = norm.fingerprint(
        trace or message, service=service, exc_class=exc_class, message=message
    )

    issue = find_issue(
        fingerprint=fingerprint, service=service, exc_class=exc_class, frames=frames
    )
    created = issue is None
    regressed = False

    if created:
        issue = Issue.objects.create(
            fingerprint=fingerprint,
            service=service,
            environment=environment,
            level=level,
            kind=kind,
            title=bounds.fit(Issue, "title", norm.title_for(trace, message=message)),
            culprit=bounds.fit(Issue, "culprit", frames[0] if frames else ""),
            # Already fitted above, with the fingerprint taken over it.
            exception_class=exc_class,
            normalised_trace="\n".join(frames),
            first_seen=occurred_at,
            last_seen=occurred_at,
            count=occurrences,
            count_since_fix=occurrences,
        )
    else:
        issue.count += occurrences
        issue.count_since_fix += occurrences
        if occurred_at > issue.last_seen:
            issue.last_seen = occurred_at
        if occurred_at < issue.first_seen:
            issue.first_seen = occurred_at
        # A fixed issue that produces an event has not been fixed — or the fix
        # has not been deployed. Either way the tracker must stop saying it is
        # closed, and it must say WHEN it came back, because the interesting
        # number is the gap between fixed_at and regressed_at.
        if issue.status == IssueStatus.FIXED:
            issue.status = IssueStatus.REGRESSED
            issue.regressed_at = now
            regressed = True
        elif issue.status == IssueStatus.MUTED and not issue.is_muted_now(now):
            # An expired mute is over. Leaving it would be a status nobody
            # revisits, which is how a muted issue outlives its reason.
            issue.status = IssueStatus.NEW
            issue.muted_until = None
        # An issue's level is the WORST it has been seen at: a bug that is
        # usually a warning and once took the process down is a fatal.
        if _severity(level) > _severity(issue.level):
            issue.level = level
        issue.save()

    event = ErrorEvent.objects.create(
        issue=issue,
        received_at=now,
        occurred_at=occurred_at,
        service=service,
        environment=environment,
        release=release,
        level=level,
        kind=kind,
        message=(message or "")[:MAX_TRACE],
        trace=trace,
        context=redact(context),
        request_path=bounds.fit(ErrorEvent, "request_path", request_path),
        trace_id=bounds.fit(ErrorEvent, "trace_id", trace_id),
        user_id=user_id or None,
        occurrences=max(1, int(occurrences)),
    )

    _cap_events(issue, int(alerts_settings.EVENTS_PER_ISSUE))
    _export_to_sentry(issue, event)
    _after_record(issue, event, created=created, regressed=regressed)
    return event


_SEVERITY = {
    Level.DEBUG: 0,
    Level.INFO: 1,
    Level.WARNING: 2,
    Level.ERROR: 3,
    Level.FATAL: 4,
}


def _severity(level: str) -> int:
    return _SEVERITY.get(level, 3)


def _cap_events(issue: Issue, keep: int) -> None:
    """Keep the last *keep* events of an issue and drop the rest.

    The issue's counters are NOT touched: a hundred-thousand-occurrence issue
    stays a hundred-thousand-occurrence issue after its events are swept. The
    events are the sample; the count is the fact.
    """
    if keep <= 0:
        return
    ids = list(
        ErrorEvent.objects.filter(issue=issue)
        .order_by("-received_at")
        .values_list("id", flat=True)[keep:]
    )
    if ids:
        ErrorEvent.objects.filter(id__in=ids).delete()


def _export_to_sentry(issue: Issue, event: ErrorEvent) -> None:
    """Forward to Sentry when a DSN is configured, and store the id back.

    Storing locally is never conditional on this. The interface is the same
    whether or not Sentry is connected — that is the whole premise of this
    library — and the forward is best-effort on top.
    """
    from .sentry import forward

    sentry_id = forward(event)
    if not sentry_id:
        return
    event.sentry_event_id = sentry_id
    event.save(update_fields=["sentry_event_id"])
    issue.sentry_event_id = sentry_id
    issue.save(update_fields=["sentry_event_id"])


def _after_record(issue: Issue, event: ErrorEvent, *, created: bool, regressed: bool) -> None:
    """Metrics, notifications and the comm fact, after commit."""
    from .metrics import observe_event
    from .notify import notify_issue

    def _run():
        try:
            observe_event(issue, created=created)
            notify_issue(issue, event, created=created, regressed=regressed)
        except Exception:
            logger.warning("alerts: post-record hooks failed", exc_info=True)
        emit_issue_fact(issue, event, created=created, regressed=regressed)

    transaction.on_commit(_run)


def issue_fact_payload(issue: Issue, event: ErrorEvent | None = None) -> dict:
    """The issue as the two emitted facts carry it. One shape, one place."""
    payload = {
        "issue_id": str(issue.id),
        "fingerprint": issue.fingerprint,
        "service": issue.service,
        "environment": issue.environment,
        "level": issue.level,
        "kind": issue.kind,
        "status": issue.status,
        "title": issue.title,
        "culprit": issue.culprit,
        "exception_class": issue.exception_class,
        "count": int(issue.count),
        "first_seen": issue.first_seen.isoformat(),
        "last_seen": issue.last_seen.isoformat(),
    }
    if issue.regressed_at:
        payload["regressed_at"] = issue.regressed_at.isoformat()
    if issue.fixed_in_version:
        payload["fixed_in_version"] = issue.fixed_in_version
    if issue.fixed_in_sha:
        payload["fixed_in_sha"] = issue.fixed_in_sha
    if event is not None:
        payload["release"] = event.release
        payload["request_path"] = event.request_path
        payload["trace_id"] = event.trace_id
    return payload


def emit_issue_fact(
    issue: Issue, event: ErrorEvent | None = None, *, created: bool, regressed: bool
) -> str:
    """Put ``alerts.issue.opened`` / ``alerts.issue.regressed`` on the bus.

    **After** the issue has committed, and inside a transaction of its own —
    not in the ingest's atomic block, which is where the rest of the fleet
    emits. The exception is deliberate and it is the whole premise of this
    library: ``emit`` marks the surrounding transaction rollback-only when it
    fails, so emitting inside the ingest would mean a broken outbox DELETES
    the alert row. The bus is the thing whose failures this store records; a
    store that loses the record when the bus is down records nothing on
    exactly the day it matters.

    So the fact is best-effort on top of a row that is already safe. A host
    that needs at-least-once delivery of it gets that from the outbox's own
    relay, once the outbox works again.
    """
    from stapel_core.comm import emit

    name = (
        EVENT_ISSUE_REGRESSED
        if regressed
        else EVENT_ISSUE_OPENED
        if created
        else ""
    )
    if not name:
        return ""
    try:
        with transaction.atomic():
            emit(name, issue_fact_payload(issue, event), key=str(issue.id))
    except Exception:
        logger.warning("alerts: %s was not emitted", name, exc_info=True)
        return ""
    return name


# ── Tracker operations (what an agent calls) ────────────────────────────


def mark_fixed(issue: Issue, *, version: str = "", sha: str = "") -> Issue:
    """Close an issue with the release that fixed it.

    ``count_since_fix`` is zeroed here, so "has anything happened since the
    fix" is a column and not a query over events that may already be swept.
    """
    issue.status = IssueStatus.FIXED
    issue.fixed_in_version = (version or "")[:64]
    issue.fixed_in_sha = (sha or "")[:64]
    issue.fixed_at = timezone.now()
    issue.regressed_at = None
    issue.muted_until = None
    issue.count_since_fix = 0
    issue.save(
        update_fields=[
            "status", "fixed_in_version", "fixed_in_sha",
            "fixed_at", "regressed_at", "muted_until", "count_since_fix",
        ]
    )
    from .metrics import refresh_open_gauges

    refresh_open_gauges()
    return issue


def set_status(issue: Issue, status: str, *, note: str | None = None, muted_until=None) -> Issue:
    """Set a status a caller is allowed to assert.

    ``regressed`` is not one of them: it is the store's verdict on evidence,
    and a caller who could set it could also hide a regression by not setting
    it. The API layer refuses it before this is reached.

    The deadline belongs to the mute and leaves with it: any transition out of
    ``muted`` clears ``muted_until``, or a reopened issue would carry a stale
    deadline that reads as "muted" to anything checking the timestamp before
    the status.
    """
    issue.status = status
    if note is not None:
        issue.note = note
    issue.muted_until = muted_until if status == IssueStatus.MUTED else None
    issue.save(update_fields=["status", "note", "muted_until"])
    from .metrics import refresh_open_gauges

    refresh_open_gauges()
    return issue


def erase_subject(user_id) -> int:
    """Forget a data subject. Returns the number of events changed.

    The user id is dropped and any context entry that could name them goes
    with it — but the EVENT stays, because an alert store's rows are the
    record of a failure, not a record about a person. What is erased is the
    link; what remains is "this crashed".
    """
    qs = ErrorEvent.objects.filter(user_id=user_id)
    changed = 0
    for event in qs.iterator():
        event.user_id = None
        event.context = _strip_subject(event.context, str(user_id))
        event.save(update_fields=["user_id", "context"])
        changed += 1
    return changed


def _strip_subject(context, subject: str):
    if isinstance(context, dict):
        return {
            k: ("<erased>" if _names_subject(v, subject) else _strip_subject(v, subject))
            for k, v in context.items()
        }
    if isinstance(context, list):
        return [_strip_subject(v, subject) for v in context]
    if isinstance(context, str) and subject and subject in context:
        return context.replace(subject, "<erased>")
    return context


def _names_subject(value, subject: str) -> bool:
    return isinstance(value, str) and bool(subject) and value == subject


__all__ = [
    "EVENT_ISSUE_OPENED",
    "EVENT_ISSUE_REGRESSED",
    "emit_issue_fact",
    "issue_fact_payload",
    "record",
    "find_issue",
    "redact",
    "is_secret_key",
    "secret_names",
    "ALERTS_REDACT_FIELDS",
    "mark_fixed",
    "set_status",
    "erase_subject",
    "MAX_CONTEXT_VALUE",
    "MAX_TRACE",
]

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

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import bounds
from . import normalise as norm
from .ignore import is_ignored
from .models import ErrorEvent, EventKind, Issue, IssueStatus, Level, ReceivedEvent
from .redaction import (  # noqa: F401 - re-exported, the historical import path
    ALERTS_REDACT_FIELDS,
    MAX_CONTEXT_VALUE,
    is_secret_key,
    redact,
    secret_names,
)

logger = logging.getLogger(__name__)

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
    event_id=None,
    source: str = "",
):
    """Store one occurrence. Returns the written :class:`ErrorEvent`, ``None``
    or :data:`DUPLICATE`.

    ``None`` means the occurrence matched the ignore set (:mod:`stapel_alerts.ignore`)
    and was deliberately not stored. It is not an error and callers must not
    treat it as one: a report carrying only ignored events is a report that
    was understood and accepted.

    ``event_id`` (a uuid minted at capture) makes the call idempotent per
    ``(source, event_id)``: the second store of one key changes nothing — no
    row, no counter, no notification — and returns :data:`DUPLICATE`.
    ``source`` is whoever minted the id (the authenticated service); empty
    means *service*. Concurrent stores of one key serialise on the ledger's
    unique index: the loser waits for the winner's commit and is the
    duplicate. Without an ``event_id`` the call behaves as it always did.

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
    occurrences = clamp_occurrences(occurrences)

    event_id = _as_uuid(event_id)
    claim = None
    if event_id is not None:
        claim = _claim(source or service, event_id)
        if claim is None:
            _forward_unforwarded(source or service, event_id)
            return DUPLICATE

    frames = norm.normalise_trace(trace) if trace else [norm.normalise_line(message)]
    fingerprint = norm.fingerprint(
        trace or message, service=service, exc_class=exc_class, message=message
    )

    issue = find_issue(
        fingerprint=fingerprint, service=service, exc_class=exc_class, frames=frames
    )
    created = False
    regressed = False
    if issue is not None:
        # Locked and re-read: two concurrent stores into one issue must add
        # up, not overwrite each other's counter.
        issue = Issue.objects.select_for_update().get(pk=issue.pk)
    else:
        issue, created = _create_issue(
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
    if not created:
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
        occurrences=occurrences,
    )

    if claim is not None:
        ReceivedEvent.objects.filter(pk=claim).update(error_event_id=event.pk)
    _cap_events(issue, int(alerts_settings.EVENTS_PER_ISSUE))
    _after_record(issue, event, created=created, regressed=regressed, claim=claim)
    return event


class _Duplicate:
    """The type of :data:`DUPLICATE`."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "DUPLICATE"


#: What :func:`record` returns for an ``event_id`` it has already stored.
DUPLICATE = _Duplicate()

#: The largest ``occurrences`` one event may carry: a PositiveIntegerField
#: holds 2**31 - 1 on every backend, and PostgreSQL refuses more.
MAX_OCCURRENCES = 2**31 - 1


def clamp_occurrences(value) -> int:
    """*value* as an int in ``[1, MAX_OCCURRENCES]``; garbage is 1."""
    try:
        return min(MAX_OCCURRENCES, max(1, int(value)))
    except (TypeError, ValueError, OverflowError):
        return 1


def _as_uuid(value):
    import uuid

    if value is None or value == "":
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _source(source: str) -> str:
    return bounds.fit(ReceivedEvent, "source", source or "unknown")


def _claim(source: str, event_id):
    """Write the ledger row for ``(source, event_id)``; its pk, or None if
    the key exists.

    In a savepoint, so a duplicate leaves the caller's transaction usable.
    Any other integrity error (an id sequence behind the rows after a
    data-only restore) is raised: the event is not stored, and its sender
    keeps it.
    """
    source = _source(source)
    try:
        with transaction.atomic():
            return ReceivedEvent.objects.create(source=source, event_id=event_id).pk
    except IntegrityError:
        if ReceivedEvent.objects.filter(source=source, event_id=event_id).exists():
            return None
        raise


def _forward_unforwarded(source: str, event_id) -> None:
    """A duplicate of a key whose Sentry forward is not done (the process
    died between the commit and the post-commit hook, or the forward
    failed): forward it now, after this transaction commits. Two concurrent
    duplicates may both forward."""
    row = (
        ReceivedEvent.objects.filter(
            source=_source(source), event_id=event_id, forwarded_at__isnull=True
        )
        .exclude(error_event_id=None)
        .values_list("pk", "error_event_id")
        .first()
    )
    if row is None:
        return
    claim, event_pk = row
    event = ErrorEvent.objects.select_related("issue").filter(pk=event_pk).first()
    if event is None:
        ReceivedEvent.objects.filter(pk=claim).update(forwarded_at=timezone.now())
        return

    def _run():
        if _export_to_sentry(event.issue, event):
            _mark_forwarded(claim)

    transaction.on_commit(_run)


def _mark_forwarded(claim) -> None:
    if claim is None:
        return
    try:
        ReceivedEvent.objects.filter(pk=claim).update(forwarded_at=timezone.now())
    except Exception:
        logger.warning("alerts: marking the Sentry forward failed", exc_info=True)


def _create_issue(*, fingerprint: str, **fields) -> tuple[Issue, bool]:
    """``(issue, created)``. A concurrent store that opened the same issue
    first wins; this one then updates it, locked, instead of failing."""
    try:
        with transaction.atomic():
            return Issue.objects.create(fingerprint=fingerprint, **fields), True
    except IntegrityError:
        return Issue.objects.select_for_update().get(fingerprint=fingerprint), False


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


def _export_to_sentry(issue: Issue, event: ErrorEvent) -> bool:
    """Forward to Sentry when a DSN is configured, and store the id back.
    Whether the forward is done: True when Sentry took it or no DSN is
    configured, False when it failed (a re-delivery forwards it again).

    Storing locally is never conditional on this. The interface is the same
    whether or not Sentry is connected — that is the whole premise of this
    library — and the forward is best-effort on top. Runs after the commit,
    outside any lock; the ids are written back by key, not by a re-save of
    rows another store may have moved since.
    """
    from .sentry import dsn, forward

    try:
        sentry_id = forward(event)
        if not sentry_id:
            return not dsn()
        event.sentry_event_id = sentry_id
        issue.sentry_event_id = sentry_id
        ErrorEvent.objects.filter(pk=event.pk).update(sentry_event_id=sentry_id)
        Issue.objects.filter(pk=issue.pk).update(sentry_event_id=sentry_id)
        return True
    except Exception:
        logger.warning("alerts: the Sentry forward failed", exc_info=True)
        return False


def _after_record(
    issue: Issue, event: ErrorEvent, *, created: bool, regressed: bool, claim=None
) -> None:
    """The Sentry forward, metrics, notifications and the comm fact, after
    commit: no network I/O runs under the issue lock. The forward is marked
    on the ledger row (*claim*) once it is done, so a re-delivery after a
    lost hook or a failed forward forwards it (``_forward_unforwarded``)."""
    from .metrics import observe_event
    from .notify import notify_issue

    def _run():
        if _export_to_sentry(issue, event):
            _mark_forwarded(claim)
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
    "DUPLICATE",
    "MAX_OCCURRENCES",
    "clamp_occurrences",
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

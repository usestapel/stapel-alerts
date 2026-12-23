"""Request/response serializers for the alerts API.

Machine-first, per the owner's ruling: an agent must be able to read the
tracker, fix a bug, and close the issue over this API. That shapes the
choices here — stable string ids, no HTML, no nested prose, every field named
the way the model names it.
"""
from rest_framework import serializers

from .models import ErrorEvent, Issue, IssueStatus

#: Statuses a CALLER may assign. `regressed` is absent on purpose: the store
#: sets it from evidence (see services.record), and a caller able to set it
#: would be able to withhold it.
SETTABLE_STATUSES = (IssueStatus.NEW, IssueStatus.FIXED, IssueStatus.MUTED)

#: Events accepted in one POST /report. Bounded because the endpoint is
#: reached with a service key from a process that may be looping.
MAX_BATCH = 100

#: Why ``POST /report`` names an event in its answer.
#: ``invalid`` (``refused_events``) — refused for good: the event fails the
#: library's own ``ReportEventSerializer`` even after the receiver's repair,
#: a check no host setting or serializer changes. ``store_failed``
#: (``retry_events``) — not stored now; send it again. ``rejected``
#: (``retry_events``) — this receiver's host ``request_serializer_class``
#: does not accept it: a statement about the receiver's configuration, so
#: the reporter keeps it and sends it again.
REASON_INVALID = "invalid"
REASON_STORE_FAILED = "store_failed"
REASON_REJECTED = "rejected"

#: The version of the rule ``ReportEventSerializer`` applies, stated in every
#: ``POST /report`` answer. A reporter believes ``invalid`` only from a
#: receiver on its own schema: another schema is another rule, and a stricter
#: one would refuse healthy events. Bump it with any change to what the wire
#: serializer accepts; ``tests/test_wire_schema.py`` pins each number to one
#: shape.
WIRE_SCHEMA = 1


class WireDateTimeField(serializers.DateTimeField):
    """An ISO 8601 date-time read by library code alone.

    Not DRF's ``DATETIME_INPUT_FORMATS`` and not the host's ``TIME_ZONE``: a
    reporter's ``occurred_at`` is valid or invalid by itself, never because
    of how the owner's project is configured. A value without an offset is
    UTC (that is what a reporter sends); with ``USE_TZ = False`` the value
    is returned naive, in the default time zone.
    """

    def to_internal_value(self, value):
        import datetime

        from django.conf import settings
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime

        parsed = None
        if isinstance(value, datetime.datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = parse_datetime(value.strip())
            except ValueError:
                parsed = None
        if parsed is None:
            self.fail("invalid", format="ISO 8601")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        if not settings.USE_TZ:
            return timezone.make_naive(parsed, timezone.get_default_timezone())
        return parsed


class IssueSerializer(serializers.ModelSerializer):
    """The tracker row. What an agent lists, reads and reconciles against."""

    id = serializers.UUIDField(read_only=True)

    class Meta:
        model = Issue
        fields = (
            "id", "fingerprint", "service", "environment", "level", "kind",
            "title", "culprit", "exception_class", "status", "note",
            "count", "count_since_fix", "first_seen", "last_seen",
            "fixed_in_version", "fixed_in_sha", "fixed_at", "regressed_at",
            "muted_until", "sentry_event_id",
        )
        read_only_fields = fields


class ErrorEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = ErrorEvent
        fields = (
            "id", "issue", "received_at", "occurred_at", "service",
            "environment", "release", "level", "kind", "message", "trace",
            "context", "request_path", "trace_id", "user_id", "occurrences",
            "sentry_event_id",
        )
        read_only_fields = fields


class IssueDetailSerializer(IssueSerializer):
    events = ErrorEventSerializer(many=True, read_only=True)

    class Meta(IssueSerializer.Meta):
        fields = IssueSerializer.Meta.fields + ("events",)
        read_only_fields = fields


class IssuePageSerializer(serializers.Serializer):
    """The envelope ``GET /issues`` returns: ``{count, offset, limit, results}``.

    Both the wire and the contract. The list view renders its response THROUGH
    this serializer and declares it as the response, so the schema cannot say
    ``Issue[]`` while the body carries a page — which is what 0.2.0 did, with
    a hand-written ``responses=IssueSerializer(many=True)`` that the generator
    had no way to check against the method body.

    ``results`` is the row serializer the view resolved through its seam
    (``SerializerSeamMixin``), so a host that swaps the row shape gets the same
    envelope around its own rows.
    """

    count = serializers.IntegerField(min_value=0)
    offset = serializers.IntegerField(min_value=0)
    limit = serializers.IntegerField(min_value=1)
    results = IssueSerializer(many=True)

    def __init__(self, *args, row_serializer_class=None, **kwargs):
        super().__init__(*args, **kwargs)
        if row_serializer_class is not None and row_serializer_class is not IssueSerializer:
            self.fields["results"] = row_serializer_class(many=True)


class IssuePatchSerializer(serializers.Serializer):
    """``PATCH /issues/{id}`` — status, note, and/or the mute deadline.

    ``muted_until`` on its own is a mute: the field has no meaning in any other
    status, so a patch that carries only the deadline sets ``status=muted``
    (``null`` for a mute with no deadline). With any status other than
    ``muted`` the deadline is ignored and cleared.
    """

    status = serializers.ChoiceField(
        choices=[s.value for s in SETTABLE_STATUSES], required=False
    )
    note = serializers.CharField(required=False, allow_blank=True)
    muted_until = serializers.DateTimeField(required=False, allow_null=True)


class IssueFixSerializer(serializers.Serializer):
    """``POST /issues/{id}/fix`` — the release that claims the fix.

    Both fields are optional and both are recorded: a CI caller has a sha, a
    human closing an issue after a hotfix may only have a version, and an
    issue closed with neither is still closed — just less useful when it
    regresses and somebody asks which deploy was supposed to have fixed it.
    """

    version = serializers.CharField(required=False, allow_blank=True, max_length=64)
    sha = serializers.CharField(required=False, allow_blank=True, max_length=64)


class ReportEventSerializer(serializers.Serializer):
    """One event in a ``POST /report`` batch — the reporter wire shape.

    ``kind="monitoring"`` is the watchdog's entry: a report that the
    monitoring stack itself has a blind spot (a scrape gap, an exporter down,
    an alertmanager silence). It carries no traceback, so ``message`` is what
    groups it, and ``context`` carries the specifics
    (``{"check": "...", "target": "...", "last_scrape": "..."}``).
    """

    #: No `max_length` on ANY of these, and that is the deliberate half of
    #: the 0.2.2 bounding work rather than an omission.
    #:
    #: The first cut declared the model's limits here too, and a live fleet
    #: showed within minutes why that is wrong: a reporter whose
    #: `request_path` was 4000 characters — a URL, i.e. something a CLIENT
    #: chose, not something the reporter did — had its ENTIRE BATCH refused
    #: with a 400 listing `request_path` and `release`. Every genuine alert
    #: travelling with it was lost, to protect a column that
    #: `stapel_alerts.bounds` was about to fit anyway.
    #:
    #: A reporter is not a user agent filling in a form. It is a process on a
    #: failure path handing over the only record of a defect, and the store's
    #: job is to KEEP that record, not to grade the submission. Length is the
    #: store's problem and the store solves it by truncating, once, at the
    #: boundary where the payload becomes model kwargs. Validation here is
    #: for what cannot be repaired — a batch that is not a list, an
    #: `occurrences` below 1, a `user_id` that is not a uuid.
    message = serializers.CharField(allow_blank=True, required=False, default="")
    trace = serializers.CharField(allow_blank=True, required=False, default="")
    service = serializers.CharField(required=False, allow_blank=True)
    level = serializers.CharField(required=False, default="error")
    kind = serializers.CharField(required=False, default="manual")
    environment = serializers.CharField(required=False, default="production")
    release = serializers.CharField(required=False, allow_blank=True, default="")
    context = serializers.JSONField(required=False, default=dict)
    request_path = serializers.CharField(required=False, allow_blank=True, default="")
    trace_id = serializers.CharField(required=False, allow_blank=True, default="")
    user_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    occurrences = serializers.IntegerField(required=False, min_value=1, default=1)
    occurred_at = WireDateTimeField(required=False, allow_null=True, default=None)
    exc_class = serializers.CharField(required=False, allow_blank=True, default="")
    event_id = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="Minted by the reporter at capture. The store keeps one event per "
        "(reporting service, event_id): a re-delivery is a duplicate, stored and "
        "counted once. Absent or null: stored without the duplicate check.",
    )


class ReportSerializer(serializers.Serializer):
    events = ReportEventSerializer(many=True, max_length=MAX_BATCH)


class RefusedEventSerializer(serializers.Serializer):
    """One event the receiver names in its answer."""

    event_id = serializers.UUIDField()
    reason = serializers.ChoiceField(choices=[REASON_INVALID, REASON_STORE_FAILED, REASON_REJECTED])
    fields = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        help_text="The fields that failed validation (reason invalid).",
    )


class ReportResultSerializer(serializers.Serializer):
    """What ``POST /report`` answers with: how the batch was disposed of."""

    accepted = serializers.IntegerField(help_text="Events stored (new or grouped into an issue).")
    ignored = serializers.IntegerField(help_text="Events dropped by the ingest rules.")
    unstorable = serializers.IntegerField(
        help_text="Events that could not be stored; logged locally, never a 500."
    )
    duplicates = serializers.IntegerField(
        help_text="Events whose event_id this store already holds for the reporting "
        "service: not stored again, not counted again. Delivered, from the "
        "reporter's point of view."
    )
    refused = serializers.IntegerField(help_text="len(refused_events).")
    schema = serializers.IntegerField(
        help_text="The wire schema this receiver validates events by (WIRE_SCHEMA). "
        "A reporter drops an event refused invalid only when it is its own."
    )
    refused_events = RefusedEventSerializer(
        many=True,
        help_text="Events refused for good, by event_id. Drop exactly these; "
        "everything else in the batch was disposed of.",
    )
    retry_events = RefusedEventSerializer(
        many=True,
        help_text="Events not stored now, by event_id: reason store_failed (the "
        "store could not write it) or rejected (this receiver's host serializer "
        "does not accept it). Keep and send them again; the duplicate check makes "
        "that safe.",
    )


__all__ = [
    "SETTABLE_STATUSES",
    "MAX_BATCH",
    "IssueSerializer",
    "IssueDetailSerializer",
    "ErrorEventSerializer",
    "IssuePageSerializer",
    "IssuePatchSerializer",
    "IssueFixSerializer",
    "ReportEventSerializer",
    "ReportSerializer",
    "ReportResultSerializer",
    "RefusedEventSerializer",
    "REASON_INVALID",
    "REASON_STORE_FAILED",
    "REASON_REJECTED",
    "WIRE_SCHEMA",
    "WireDateTimeField",
]

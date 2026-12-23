"""The alert tables hold COPIES of error text; a CDN ref quoted in a message
is not a claim. stapel-core's data audit (``cdn_claims_audit``) reads
``CDN_EXEMPT_FIELDS``; a core that predates it ignores the attribute."""
import pytest

from stapel_alerts.models import ErrorEvent, Issue, Service

REF = "image/" + "a" * 64

#: Every text/JSON column, and why it is or is not exempt.
EXEMPT = {
    # `note` is human-written triage text: a screenshot ref pasted there is
    # genuinely held, so it stays visible to the audit.
    Issue: {"title", "culprit", "normalised_trace"},
    ErrorEvent: {"message", "trace", "context", "request_path"},
    Service: set(),
}


def _text_columns(model):
    from django.db import models as m

    return {
        f.name
        for f in model._meta.concrete_fields
        if isinstance(f, (m.CharField, m.TextField, m.JSONField))
    }


@pytest.mark.parametrize("model", [Issue, ErrorEvent, Service])
def test_every_exemption_names_a_real_column_with_a_reason(model):
    declared = getattr(model, "CDN_EXEMPT_FIELDS", {})
    assert set(declared) == EXEMPT[model]
    assert set(declared) <= _text_columns(model)
    assert all(isinstance(r, str) and r.strip() for r in declared.values())


def test_the_audit_does_not_count_a_quoted_ref_as_a_held_one():
    try:
        from stapel_core.django.cdn.claims import is_exempt
    except ImportError:
        # A core without the claims audit: the attribute is a plain class
        # attribute, and the models load and work with it.
        assert Issue._meta.get_field("title") and ErrorEvent._meta.get_field("message")
        return
    for model, names in EXEMPT.items():
        for name in names:
            assert is_exempt(model, name), f"{model.__name__}.{name}"
    # Left in: identifiers that cannot hold the ref shape, and the one
    # column a person writes.
    assert not is_exempt(Issue, "fingerprint")
    assert not is_exempt(Issue, "note")


@pytest.mark.django_db
def test_a_ref_quoted_in_an_alert_is_not_an_audit_finding():
    from io import StringIO

    from django.core.management import call_command, get_commands

    from stapel_alerts.services import record

    record(
        message=f"cdn: unresolved ref {REF}",
        trace=f"Traceback ...\nValueError: {REF}",
        service="svc-test",
        context={"ref": REF},
        request_path=f"/cdn/{REF}",
    )
    if "cdn_claims_audit" not in get_commands():
        # A core without the audit has nothing to be quiet towards.
        assert ErrorEvent.objects.count() == 1
        return
    out = StringIO()
    try:
        call_command("cdn_claims_audit", "--json", stdout=out)
    except SystemExit:
        pass
    assert "alerts." not in out.getvalue()

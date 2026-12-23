"""An alerts owner whose environment carries the fleet's OWNER_URL.

Under ``MODE="auto"`` the presence of OWNER_URL makes a process a reporter.
An owner that shares the fleet environment therefore resolves as a reporter:
it posts its own alerts over HTTP (to itself, or to an address that does not
answer from inside), and it does not register the GDPR provider for the rows
it holds. Ownership is not guessed by comparing URLs; it is read from what
the process serves.
"""
import logging

import pytest

from stapel_alerts import transport
from stapel_alerts.checks import (
    E_OWNER_RESOLVES_AS_REPORTER,
    W_OWNER_URL_IN_OWNER_MODE,
    check_alerts_configuration,
    serves_report_endpoint,
)

REPORT = "/alerts/api/v1/report"
OWNER_IN_A_SHARED_ENV = {
    "SERVICE": "svc-alerts",
    "OWNER_URL": "http://alerts-owner.internal:8000",
    "SERVICE_KEY": "fleet-key",
    "FALLBACK": {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "c"},
}


def _ids(issues):
    return [issue.id for issue in issues]


def test_the_fact_an_owner_with_owner_url_resolves_as_a_reporter(settings):
    settings.STAPEL_ALERTS = OWNER_IN_A_SHARED_ENV
    assert serves_report_endpoint() is True
    assert transport.resolve_mode() == "reporter"


def test_an_owner_that_resolves_as_a_reporter_is_a_boot_error(settings):
    from django.core.checks import ERROR

    settings.STAPEL_ALERTS = OWNER_IN_A_SHARED_ENV
    found = [i for i in check_alerts_configuration(None) if i.id == E_OWNER_RESOLVES_AS_REPORTER]
    assert found and found[0].level == ERROR


def test_saying_owner_explicitly_clears_it(settings):
    settings.STAPEL_ALERTS = {**OWNER_IN_A_SHARED_ENV, "MODE": "owner"}
    ids = _ids(check_alerts_configuration(None))
    assert E_OWNER_RESOLVES_AS_REPORTER not in ids
    assert W_OWNER_URL_IN_OWNER_MODE in ids


def test_a_reporter_that_does_not_serve_the_store_is_not_flagged(settings):
    settings.ROOT_URLCONF = "stapel_alerts.tests.urls_reporter"
    settings.STAPEL_ALERTS = OWNER_IN_A_SHARED_ENV
    assert serves_report_endpoint() is False
    assert check_alerts_configuration(None) == []


def test_a_forced_reporter_is_its_operators_word(settings):
    """MODE="reporter" with the receiver mounted is a stated choice."""
    settings.STAPEL_ALERTS = {**OWNER_IN_A_SHARED_ENV, "MODE": "reporter"}
    assert E_OWNER_RESOLVES_AS_REPORTER not in _ids(check_alerts_configuration(None))


def test_a_subclassed_receiver_still_counts_as_serving(settings):
    from django.urls import path

    from stapel_alerts.views import ReportView

    class _Seamed(ReportView):
        pass

    class _Conf:
        urlpatterns = [path("r", _Seamed.as_view())]

    assert serves_report_endpoint(_Conf) is True


@pytest.mark.django_db
def test_the_owner_notices_once_that_it_receives_its_own_reports(
    settings, staff_client, monkeypatch, caplog
):
    from stapel_alerts import views

    settings.STAPEL_ALERTS = OWNER_IN_A_SHARED_ENV
    monkeypatch.setattr(views, "_own_report_noticed", False)
    body = {"events": [{"message": "posted to myself", "service": "svc-alerts"}]}

    with caplog.at_level(logging.WARNING, logger="stapel_alerts.views"):
        assert staff_client.post(REPORT, body, format="json").status_code == 202
        assert staff_client.post(REPORT, body, format="json").status_code == 202

    lines = [r for r in caplog.records if "received a report from its own service name" in r.getMessage()]
    assert len(lines) == 1
    # Handled locally all the same: the events are in this store.
    from stapel_alerts.models import ErrorEvent

    assert ErrorEvent.objects.filter(message="posted to myself").count() == 2


@pytest.mark.django_db
def test_a_report_from_another_service_is_not_noticed(settings, staff_client, monkeypatch, caplog):
    from stapel_alerts import views

    settings.STAPEL_ALERTS = OWNER_IN_A_SHARED_ENV
    monkeypatch.setattr(views, "_own_report_noticed", False)
    body = {"events": [{"message": "from billing", "service": "svc-billing"}]}

    with caplog.at_level(logging.WARNING, logger="stapel_alerts.views"):
        assert staff_client.post(REPORT, body, format="json").status_code == 202

    assert not [r for r in caplog.records if "its own service name" in r.getMessage()]

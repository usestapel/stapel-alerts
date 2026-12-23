"""Boot-time checks — the misconfigurations that make this module silent.

Every one of these describes a deployment that looks installed and reports
nothing. That is the failure mode worth a check: a store that is loudly broken
gets fixed on the first day, a store that quietly records nothing is found
during the next outage.
"""
from django.core.checks import Error, Warning, register

E_NO_SERVICE = "stapel_alerts.E001"
E_REPORTER_NO_KEY = "stapel_alerts.E002"
W_NO_FALLBACK = "stapel_alerts.W001"
W_OWNER_URL_IN_OWNER_MODE = "stapel_alerts.W002"
W_WATCHDOG_NOT_SCHEDULED = "stapel_alerts.W003"
W_OWNER_RESOLVES_AS_REPORTER = "stapel_alerts.W004"


@register()
def check_alerts_configuration(app_configs, **kwargs):
    from .conf import alerts_settings
    from .transport import resolve_mode

    issues = []
    mode = resolve_mode()

    if not alerts_settings.SERVICE:
        issues.append(
            Error(
                'STAPEL_ALERTS["SERVICE"] is empty — every alert this process '
                'files will be attributed to "unknown".',
                hint='Set STAPEL_ALERTS = {"SERVICE": "svc-name"}. The name is '
                "how an issue is routed, filtered and closed; a tracker whose "
                "rows nobody can attribute is a log file with a database bill.",
                id=E_NO_SERVICE,
            )
        )

    auto = (alerts_settings.MODE or "auto").lower() not in ("owner", "reporter")
    if mode == "reporter" and auto and serves_report_endpoint():
        issues.append(
            # A Warning in this minor; an Error from the next one.
            Warning(
                "This process serves the alerts report endpoint (it is the "
                'alerts owner), but MODE is "auto" and OWNER_URL is set, so it '
                "resolves as a REPORTER: its own alerts go over HTTP to "
                "OWNER_URL instead of into its store, and the GDPR provider for "
                "the rows it holds is not registered.",
                hint='Set STAPEL_ALERTS["MODE"] = "owner" explicitly in this '
                "service. An OWNER_URL inherited from a shared fleet environment "
                "is the usual cause. This check becomes an error in the next "
                "minor release.",
                id=W_OWNER_RESOLVES_AS_REPORTER,
            )
        )

    if mode == "reporter":
        if not alerts_settings.SERVICE_KEY:
            issues.append(
                Error(
                    'STAPEL_ALERTS["OWNER_URL"] is set but SERVICE_KEY is empty '
                    "— every report will be refused and every alert will go to "
                    "the fallback channel, or nowhere.",
                    hint="Create the service row on the owner "
                    "(manage.py alerts_service <name>) and put the key it "
                    "prints into STAPEL_ALERTS[\"SERVICE_KEY\"]. It is shown once.",
                    id=E_REPORTER_NO_KEY,
                )
            )
        if not _fallback_configured(alerts_settings):
            issues.append(
                Warning(
                    "This process reports to an alerts owner over HTTP and has "
                    "no fallback channel configured. When the owner is "
                    "unreachable its alerts will be buffered and then dropped, "
                    "silently — which is the exact situation an alert store "
                    "exists to prevent.",
                    hint='Set STAPEL_ALERTS["FALLBACK"] = '
                    '{"TELEGRAM_BOT_TOKEN": ..., "TELEGRAM_CHAT_ID": ...}, or '
                    'point STAPEL_ALERTS["NOTIFY"] at your own '
                    "notify(subject, body) callable.",
                    id=W_NO_FALLBACK,
                )
            )
    elif alerts_settings.OWNER_URL:
        issues.append(
            Warning(
                'MODE is "owner" but OWNER_URL is set. The URL is ignored: this '
                "process writes to its own database.",
                hint="Remove OWNER_URL here, or set MODE to \"reporter\" if this "
                "process was meant to report elsewhere.",
                id=W_OWNER_URL_IN_OWNER_MODE,
            )
        )

    return issues


@register()
def check_watchdog_is_scheduled(app_configs, **kwargs):
    """A configured blind-spot watchdog that nothing ever runs.

    This is the check with the sharpest point in the module. Every other
    misconfiguration here produces silence where there should be alerts; this
    one produces silence that looks exactly like health — a Prometheus URL in
    settings, a watchdog that has never run once, and a fleet whose monitoring
    could have been blind for a month.

    Deliberately silent when the host has no beat schedule at all: a
    deployment that schedules nothing with Celery is running cron or a k8s
    CronJob, and that is not this check's business. Say so explicitly with
    ``STAPEL_ALERTS["MONITORING"]["SCHEDULED"] = True``.
    """
    from django.conf import settings

    from .beat import WATCH_TASK_NAME
    from .monitoring import is_configured, monitoring_settings

    if not is_configured() or monitoring_settings().get("SCHEDULED"):
        return []

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None) or {}
    if not schedule:
        return []
    if any(entry.get("task") == WATCH_TASK_NAME for entry in schedule.values()):
        return []

    return [
        Warning(
            'STAPEL_ALERTS["MONITORING"]["PROMETHEUS_URL"] is set but '
            f"CELERY_BEAT_SCHEDULE has no entry for {WATCH_TASK_NAME}: this "
            "process runs beat for other work and never runs the blind-spot "
            "watchdog. A watchdog that never runs and a fleet with nothing "
            "wrong produce the same output.",
            hint="CELERY_BEAT_SCHEDULE = {**get_alerts_beat_schedule(), ...} "
            "(stapel_alerts.beat) — or run `manage.py alerts_watch_monitoring` "
            'from cron and set STAPEL_ALERTS["MONITORING"]["SCHEDULED"] = True '
            "to declare that you did.",
            id=W_WATCHDOG_NOT_SCHEDULED,
        )
    ]


def serves_report_endpoint(urlconf=None) -> bool:
    """Whether the URLconf mounts ``ReportView`` (or a subclass).

    Read from ``ROOT_URLCONF``; a per-request ``request.urlconf`` (host-based
    routing) is not seen.
    """
    try:
        from django.urls import URLPattern, URLResolver, get_resolver

        from .views import ReportView
    except Exception:  # pragma: no cover - a broken install is another check's job
        return False

    def _walk(patterns) -> bool:
        for pattern in patterns:
            if isinstance(pattern, URLResolver):
                if _walk(pattern.url_patterns):
                    return True
            elif isinstance(pattern, URLPattern):
                view_class = getattr(pattern.callback, "view_class", None)
                if isinstance(view_class, type) and issubclass(view_class, ReportView):
                    return True
        return False

    try:
        return _walk(get_resolver(urlconf).url_patterns)
    except Exception:
        # An unimportable URLconf is Django's own check (urls.E004 & co).
        return False


def _fallback_configured(alerts_settings) -> bool:
    notify = alerts_settings.NOTIFY
    if callable(notify):
        return True
    if isinstance(notify, str) and notify not in ("telegram", "none", ""):
        return True
    fallback = alerts_settings.FALLBACK or {}
    return bool(fallback.get("TELEGRAM_BOT_TOKEN") and fallback.get("TELEGRAM_CHAT_ID"))


__all__ = [
    "check_alerts_configuration",
    "check_watchdog_is_scheduled",
    "E_NO_SERVICE",
    "E_REPORTER_NO_KEY",
    "serves_report_endpoint",
    "W_NO_FALLBACK",
    "W_OWNER_URL_IN_OWNER_MODE",
    "W_WATCHDOG_NOT_SCHEDULED",
    "W_OWNER_RESOLVES_AS_REPORTER",
]

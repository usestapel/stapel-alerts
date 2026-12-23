"""One locally produced event must never hold the reporter's buffer hostage.

The receiver validates every event of a batch and answers 400 for the whole
batch when one is invalid. A reporter that re-buffers a rejected batch sends
the same poison with every following event, and nothing reaches the store
until ``BUFFER_MAX`` newer events evict it. Two defences, both tested here
through the REAL receiver (``urlopen`` is routed into the Django test client,
so the reporter's real ``_post`` and its error handling run):

* the capture-time payload satisfies every constraint of
  ``ReportEventSerializer`` and of the store (no non-finite numbers, NULs or
  lone surrogates, non-blank vocabularies, a uuid or no ``user_id``);
* the receiver repairs, before validating, what an older reporter holds.

A batch the receiver still refuses is held whole, as in 0.5.1: a refusal is
no proof of which event is bad, and dropping on it loses healthy events.
"""
import decimal
import io
import json
import math
import urllib.error

import pytest
from django.urls import include, path
from rest_framework.views import APIView

import stapel_alerts
from stapel_alerts import transport
from stapel_alerts._capture import capture
from stapel_alerts.models import ErrorEvent, Service

pytestmark = pytest.mark.django_db(transaction=True)


class _Probe(APIView):
    """A host view a client can reach with any path segment."""

    authentication_classes: list = []
    permission_classes: list = []

    def get(self, request, slug):
        # On PostgreSQL a NUL in a query parameter is itself the 500
        # (DataError); elsewhere the view fails after it.
        list(Service.objects.filter(name=slug)[:1])
        raise RuntimeError("probe failed")


urlpatterns = [
    path("probe/<str:slug>/", _Probe.as_view()),
    path("", include("stapel_alerts.tests.urls")),
]


class _Response:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def receiver(settings, monkeypatch):
    """Reporter settings, and ``urlopen`` answered by the real ``POST /report``.

    ``receiver.override`` (a callable on the decoded body) may answer a status
    instead of the receiver; ``receiver.calls`` records each body's messages.
    """
    from rest_framework.test import APIClient

    _, key = Service.create_with_key("svc-billing")
    settings.STAPEL_ALERTS = {
        "SERVICE": "svc-billing",
        "RATE_LIMIT": 100000,
        "OWNER_URL": "https://owner.example.com",
        "SERVICE_KEY": key,
        "NOTIFY": "none",
        "FALLBACK_AFTER_MINUTES": 60,
        "RETRY_BACKOFF": [],
        # Every event row is kept, so "stored once" can be counted.
        "EVENTS_PER_ISSUE": 100000,
        "BUFFER_MAX": 5000,
    }
    client = APIClient()

    class _Receiver:
        override = None
        calls: list = []

    state = _Receiver()
    state.calls = []

    def _urlopen(request, timeout=None):
        body = request.data
        try:
            messages = [e.get("message") for e in json.loads(body)["events"]]
        except Exception:
            messages = None
        state.calls.append(messages)
        status = state.override(body) if state.override else None
        if status is None:
            response = client.post(
                "/alerts/api/v1/report",
                data=body,
                content_type="application/json",
                HTTP_X_SERVICE_KEY=request.headers.get("X-service-key"),
            )
            status = response.status_code
        if isinstance(status, Exception):
            raise status
        if 200 <= status < 300:
            return _Response(status)
        raise urllib.error.HTTPError(request.full_url, status, "refused", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(transport.urllib.request, "urlopen", _urlopen)
    return state


def _healthy(n=3):
    for i in range(n):
        assert capture(f"healthy-{i}", context={"i": i}) is True


def _assert_healthy_delivered(n=3):
    assert stapel_alerts.flush(2) is True
    stored = set(ErrorEvent.objects.values_list("message", flat=True))
    assert {f"healthy-{i}" for i in range(n)} <= stored, stored
    assert len(transport.buffer) == 0
    # The next flush is clean too: nothing poisoned is left to re-send.
    assert capture("after", context={}) is True
    assert stapel_alerts.flush(2) is True
    assert len(transport.buffer) == 0


TRIGGERS = {
    "inf-in-context": dict(message="ratio", context={"ratio": math.inf}),
    "nan-in-context": dict(message="ratio-nan", context={"r": [math.nan]}),
    "minus-inf-key-deep": dict(message="neg", context={"a": {"b": -math.inf}}),
    "float-subclass-inf": dict(message="sub", context={"r": type("F", (float,), {})("inf")}),
    "decimal-nan": dict(message="dec", context={"d": decimal.Decimal("NaN")}),
    "nul-in-message": dict(message="bad\x00message"),
    "nul-in-context": dict(message="ctx-nul", context={"q": "a\x00b"}),
    "nul-in-request-path": dict(message="path", request_path="/probe/\x00/"),
    "surrogate-in-message": dict(message="bad\udc80message"),
    "surrogate-in-context-key": dict(message="key", context={"k\ud800": 1}),
    "non-uuid-user-id": dict(message="user", user_id=5),
    "nul-in-trace-id": dict(message="trace", trace_id="t\x00"),
}


@pytest.mark.parametrize("trigger", sorted(TRIGGERS))
def test_reporter_a_poisoned_event_does_not_hold_the_healthy_ones(receiver, trigger):
    kwargs = dict(TRIGGERS[trigger])
    message = kwargs.pop("message")
    assert capture(message, **kwargs) is True
    _healthy()

    _assert_healthy_delivered()
    # Sanitised at capture, so the poisoned event itself is stored as well.
    stored = list(ErrorEvent.objects.values_list("message", flat=True))
    assert any(m.startswith(message.split("\x00")[0].split("\udc80")[0]) for m in stored), stored


@pytest.mark.parametrize("trigger", sorted(TRIGGERS))
def test_owner_a_poisoned_event_is_stored_sanitised(settings, trigger):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-owner", "RATE_LIMIT": 100000}
    kwargs = dict(TRIGGERS[trigger])
    message = kwargs.pop("message")

    assert capture(message, **kwargs) is True
    assert stapel_alerts.flush(2) is True

    event = ErrorEvent.objects.get()
    text = json.dumps([event.message, event.request_path, event.trace_id, event.context])
    assert "\\u0000" not in text and "\x00" not in text
    assert "\\udc80" not in text and "\\ud800" not in text
    assert "Infinity" not in text.replace('"Infinity"', "").replace('"-Infinity"', "")
    assert "NaN" not in text.replace('"NaN"', "")
    assert event.user_id is None


def test_non_finite_numbers_are_strings():
    copied = transport.json_safe({"a": math.inf, "b": -math.inf, "c": math.nan, "d": 1.5})
    assert copied == {"a": "Infinity", "b": "-Infinity", "c": "NaN", "d": 1.5}
    json.dumps(copied, allow_nan=False)


def test_the_encoder_never_writes_non_finite_json():
    body = transport._encode([{"message": "m", "context": {"x": math.inf}, "n": math.nan}])
    assert b"Infinity" not in body.replace(b'"Infinity"', b"")
    assert b"NaN" not in body.replace(b'"NaN"', b"")
    json.loads(body, parse_constant=lambda c: pytest.fail(f"non-finite {c}"))


@pytest.mark.parametrize("field, default", [("level", "error"), ("environment", "production")])
def test_a_blank_vocabulary_field_gets_its_default(receiver, settings, field, default):
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "ENVIRONMENT": ""}
    kwargs = {"level": " "} if field == "level" else {}
    assert capture("blank", **kwargs) is True
    _healthy()
    _assert_healthy_delivered()
    assert getattr(ErrorEvent.objects.get(message="blank"), field) == default


def test_a_client_reaches_the_5xx_input_with_a_nul_in_the_path(receiver, settings):
    """``GET /probe/%00/`` on a DRF view that fails: the path the 5xx input
    records carries a NUL, which the receiver's CharField refuses."""
    from rest_framework.test import APIClient

    settings.ROOT_URLCONF = __name__
    settings.REST_FRAMEWORK = {
        **(getattr(settings, "REST_FRAMEWORK", None) or {}),
        "EXCEPTION_HANDLER": "stapel_alerts.inputs.alerts_exception_handler",
    }
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "CAPTURE_5XX": True}

    response = APIClient(raise_request_exception=False).get("/probe/%00/")
    assert response.status_code == 500
    _healthy()
    _assert_healthy_delivered()
    probe = ErrorEvent.objects.get(kind="exception")
    assert probe.message.startswith(("RuntimeError: probe failed", "DataError: PostgreSQL text fields cannot contain NUL")), probe.message
    assert probe.request_path.startswith("/probe/") and "\x00" not in probe.request_path


# ── a refusal holds the batch; healthy events are never lost ────────────
#
# A 400 on one event is no proof that this event is the bad one (an outage
# that starts or ends mid-attempt, one misconfigured replica of two), so a
# refused batch is held whole, as in 0.5.1, and the owner counts as down.


def _drain(receiver, attempts=50):
    """Deliver what is held, attempt after attempt, until nothing is."""
    for _ in range(attempts):
        if transport.deliver([], respect_backoff=False) and not len(transport.buffer):
            return True
    return False


def _assert_each_stored_once(n):
    messages = list(ErrorEvent.objects.values_list("message", flat=True))
    assert sorted(messages) == sorted(f"m-{i}" for i in range(n)), (len(messages), n)
    assert transport.buffer.dropped == 0


def _batch(n):
    return [{"message": f"m-{i}", "level": "error"} for i in range(n)]


@pytest.fixture
def fallback(settings):
    sent = []
    settings.STAPEL_ALERTS = {
        **settings.STAPEL_ALERTS,
        "FALLBACK_AFTER_MINUTES": 0,
        "NOTIFY": lambda subject, body: sent.append(subject) or True,
    }
    return sent


@pytest.mark.parametrize("status", [400, 413])
def test_a_refused_batch_is_held_whole_and_the_fallback_names_the_refusal(receiver, fallback, status):
    receiver.override = lambda body: status

    for i in range(5):
        assert capture(f"m-{i}", context={}) is True
    assert stapel_alerts.flush(2) is False

    assert len(transport.buffer) == 5
    assert transport.buffer.dropped == 0
    assert transport.buffer.down_since is not None
    assert fallback and f"refuses the batch (HTTP {status})" in fallback[-1], fallback
    assert ErrorEvent.objects.count() == 0

    receiver.override = None
    assert _drain(receiver)
    _assert_each_stored_once(5)


def test_an_outage_that_starts_mid_attempt_loses_nothing(receiver, fallback):
    """250 events = three chunks: the first is accepted, then 400 for ever."""
    outage = {"on": True}
    receiver.override = lambda body: 400 if outage["on"] and len(receiver.calls) > 1 else None

    assert transport.deliver(_batch(250), respect_backoff=False) is False
    assert len(transport.buffer) == 150
    assert transport.buffer.dropped == 0
    assert fallback and "refuses the batch (HTTP 400)" in fallback[-1]
    for _ in range(5):
        assert transport.deliver([], respect_backoff=False) is False
    assert len(transport.buffer) == 150

    outage["on"] = False
    assert _drain(receiver)
    _assert_each_stored_once(250)


@pytest.mark.parametrize("n, refused", [(2, 2), (3, 2), (4, 3), (5, 3), (64, 3)])
def test_an_outage_that_ends_mid_attempt_loses_nothing(receiver, n, refused):
    receiver.override = lambda body: 400 if len(receiver.calls) <= refused else None

    transport.deliver(_batch(n), respect_backoff=False)
    assert _drain(receiver)
    _assert_each_stored_once(n)


@pytest.mark.parametrize("n", [64, 1000])
def test_one_misconfigured_replica_of_two_loses_nothing(receiver, n):
    """Requests alternate between a replica that refuses everything and a
    healthy one."""
    receiver.override = lambda body: 400 if len(receiver.calls) % 2 == 0 else None
    calls_before = len(receiver.calls)

    transport.deliver(_batch(n), respect_backoff=False)
    assert _drain(receiver, attempts=200)
    _assert_each_stored_once(n)
    # One request per chunk per attempt, never one per event.
    assert len(receiver.calls) - calls_before <= 4 * ((n + 99) // 100)


def test_a_refused_lone_event_holds_the_batch_until_eviction(receiver, settings):
    """The known limit, as in 0.5.1: an event the receiver refuses for a
    reason the reporter cannot repair holds the batch until BUFFER_MAX newer
    events evict it."""
    settings.STAPEL_ALERTS = {**settings.STAPEL_ALERTS, "BUFFER_MAX": 3}
    receiver.override = lambda body: 400 if any(
        e.get("message") == "unrepairable" for e in json.loads(body)["events"]
    ) else None

    assert transport.deliver([{"message": "unrepairable"}], respect_backoff=False) is False
    assert transport.deliver(_batch(2), respect_backoff=False) is False
    assert len(transport.buffer) == 3 and ErrorEvent.objects.count() == 0

    # The fourth event evicts the oldest (BUFFER_MAX), counted as buffer_full.
    assert transport.deliver([{"message": "m-2", "level": "error"}], respect_backoff=False) is True
    assert sorted(ErrorEvent.objects.values_list("message", flat=True)) == ["m-0", "m-1", "m-2"]
    assert transport.buffer.dropped == 1 and len(transport.buffer) == 0


@pytest.mark.parametrize(
    "failure",
    [401, 403, 422, 429, 500, 503, urllib.error.URLError("refused")],
    ids=["401", "403", "422", "429", "500", "503", "network"],
)
def test_other_failures_keep_the_buffer_and_the_backoff(receiver, failure):
    receiver.override = lambda body: failure

    assert transport.deliver([{"message": "m-0"}, {"message": "m-1"}], respect_backoff=False) is False
    assert len(transport.buffer) == 2
    assert transport.buffer.failures == 1
    assert ErrorEvent.objects.count() == 0


def test_the_fallback_says_cannot_reach_when_nothing_answered(receiver, fallback):
    receiver.override = lambda body: urllib.error.URLError("refused")

    assert transport.deliver([{"message": "m-0"}], respect_backoff=False) is False
    assert fallback and "cannot reach the alert store" in fallback[-1]



def test_a_huge_int_in_context_does_not_stall_the_buffer(receiver):
    assert capture("huge-int", context={"n": 10**5000, "small": 7}) is True
    _healthy()

    _assert_healthy_delivered()
    context = ErrorEvent.objects.get(message="huge-int").context
    assert context["small"] == 7
    assert context["n"].startswith("<int")


# ── the receiver repairs what an older reporter holds ───────────────────


def test_the_receiver_accepts_an_old_reporters_poisoned_batch(api_client):
    _, key = Service.create_with_key("svc-old")
    body = (
        '{"events": ['
        '{"message": "old-healthy-0"},'
        '{"message": "old-bad\\u0000msg", "context": {"r": NaN, "s": Infinity}, "user_id": "5",'
        ' "request_path": "/x\\u0000", "level": ""},'
        '{"message": "old-healthy-1"}'
        "]}"
    )

    response = api_client.post(
        "/alerts/api/v1/report", data=body, content_type="application/json",
        HTTP_X_SERVICE_KEY=key,
    )

    assert response.status_code == 202, response.content
    assert json.loads(response.content)["accepted"] == 3
    bad = ErrorEvent.objects.get(message__startswith="old-bad")
    assert "\x00" not in bad.message and "\x00" not in bad.request_path
    assert bad.context == {"r": "NaN", "s": "Infinity"}
    assert bad.user_id is None and bad.level == "error"
    assert {"old-healthy-0", "old-healthy-1"} <= set(ErrorEvent.objects.values_list("message", flat=True))

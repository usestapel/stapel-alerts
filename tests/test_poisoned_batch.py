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
* a validation rejection (400/413) is bisected: healthy events of the
  batch are delivered, the rejected one is dropped and counted. A 401, 403,
  422 (nothing storable: the owner's store may be down), 429, 5xx or a
  network error keeps the backoff and the buffer.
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


# ── the backstop: a rejected batch is bisected, not held ────────────────


def _reject_marked(status):
    def _override(body):
        events = json.loads(body)["events"]
        return status if any(e.get("message") == "reject-me" for e in events) else None

    return _override


@pytest.mark.parametrize("status", [400, 413])
def test_a_validation_rejection_drops_only_the_rejected_event(receiver, status):
    receiver.override = _reject_marked(status)
    dropped_before = transport.buffer.dropped

    assert capture("healthy-0", context={}) is True
    assert capture("reject-me", context={}) is True
    assert capture("healthy-1", context={}) is True
    assert capture("healthy-2", context={}) is True

    _assert_healthy_delivered()
    assert not ErrorEvent.objects.filter(message="reject-me").exists()
    assert transport.buffer.dropped == dropped_before + 1


def test_a_rejected_batch_is_bisected_in_one_attempt(receiver):
    receiver.override = _reject_marked(400)
    batch = [{"message": f"healthy-{i}", "level": "error"} for i in range(7)]
    batch.insert(3, {"message": "reject-me", "level": "error"})

    assert transport.deliver(batch, respect_backoff=False) is True
    assert set(ErrorEvent.objects.values_list("message", flat=True)) == {f"healthy-{i}" for i in range(7)}
    assert len(receiver.calls) <= 1 + 2 * math.ceil(math.log2(len(batch)))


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


# ── a systemic 400 is an unavailable owner, not a bad event ─────────────


def test_a_400_to_every_request_holds_everything_and_raises_the_fallback(receiver, settings):
    """An owner that refuses every request (its ALLOWED_HOSTS lacks the name
    the reporter uses, a proxy, a wrong scheme) is down, not picky: nothing
    is dropped, flush() says so and the fallback channel is used."""
    sent = []
    settings.STAPEL_ALERTS = {
        **settings.STAPEL_ALERTS,
        "FALLBACK_AFTER_MINUTES": 0,
        "NOTIFY": lambda subject, body: sent.append(subject) or True,
    }
    receiver.override = lambda body: 400

    for i in range(5):
        assert capture(f"m-{i}", context={}) is True
    assert stapel_alerts.flush(2) is False

    assert len(transport.buffer) == 5
    assert transport.buffer.dropped == 0
    assert transport.buffer.down_since is not None
    assert sent and "cannot reach the alert store" in sent[0]
    assert ErrorEvent.objects.count() == 0


def test_a_systemic_400_costs_a_bounded_number_of_requests(receiver):
    receiver.override = lambda body: 400
    batch = [{"message": f"m-{i}", "level": "error"} for i in range(64)]

    assert transport.deliver(batch, respect_backoff=False) is False
    assert len(transport.buffer) == 64
    assert len(receiver.calls) <= 4, receiver.calls


def test_a_lone_bad_event_is_held_until_a_healthy_one_joins_it(receiver):
    receiver.override = _reject_marked(400)
    dropped_before = transport.buffer.dropped

    assert capture("reject-me", context={}) is True
    assert stapel_alerts.flush(2) is False
    assert len(transport.buffer) == 1
    assert transport.buffer.dropped == dropped_before

    assert capture("healthy-0", context={}) is True
    assert stapel_alerts.flush(2) is True
    assert len(transport.buffer) == 0
    assert transport.buffer.dropped == dropped_before + 1
    assert list(ErrorEvent.objects.values_list("message", flat=True)) == ["healthy-0"]


def test_two_bad_events_do_not_hide_a_healthy_newest_one(receiver):
    receiver.override = _reject_marked(400)
    batch = [
        {"message": "reject-me", "level": "error"},
        {"message": "reject-me", "level": "error"},
        {"message": "healthy-0", "level": "error"},
    ]

    assert transport.deliver(batch, respect_backoff=False) is True
    assert list(ErrorEvent.objects.values_list("message", flat=True)) == ["healthy-0"]
    assert len(transport.buffer) == 0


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

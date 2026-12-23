"""An issue opened by 0.5.2 is the issue the same failure groups into now.

The expected values were produced by ``stapel-alerts==0.5.2`` from PyPI,
running ``fingerprint_cases`` exactly as below (owner mode, service
``svc-orders``). A changed fingerprint reopens every such existing issue as a
new one, with a new-issue notification.

Redaction still applies: a value under a secret key name never reaches the
stored message or trace. Where the fingerprint 0.5.2 took was itself taken
over the secret's own text, it changes (``CHANGED``, with the reason).
"""
import logging

import pytest

import stapel_alerts
from stapel_alerts._capture import capture
from stapel_alerts.inputs import AlertsLogHandler
from stapel_alerts.models import ErrorEvent, Issue

from . import fingerprint_cases

pytestmark = pytest.mark.django_db(transaction=True)

FINGERPRINTS_052 = {
    "capture_chained_exception": "acdc0df94b7d845fcb293438d149899df3eb659e215fe44c1abc7d251ddd37cb",
    "capture_dict": "fff24ecce9f5ff23419de728379a3cbb3ccba356ea603e736f1138b5a21ebb17",
    "capture_dict_exception": "6e9a213f468d7898ca0c8410042a390465fb008289f8e0b37fb1d110e8adacef",
    "capture_list": "7efe5fd369871dec1864501755ff23f0fba8e6b188358dfeb74ec0e3c725a422",
    "capture_list_exception": "062d8b5570ec1c3842788118c969381712a2a6aa2093ec813edce740636fa582",
    "capture_nested_exception": "23887dc692925ab16678da993ff65ccd76dd90291f12408bb25e7fbba6473e45",
    "capture_number_secret_exception": "88c4545553b82a04ab997cc2e82e8f4bda0c47d7ffe7aa465ef108a051cf9b1a",
    "capture_plain_exception": "c0caf7c14eacb5a351d070954718293b1cd70ca7be92716e172e8022e45b1dc5",
    "capture_text": "d70e0de7490f019e746534b0e965ec7c2bd3880e9217e17718de6ef582576de4",
    "capture_tuple_value_exception": "4b3f4a9f5632090e7cea379b29823ec90a6807653a2ccf164df10c1dcba11ef2",
    "capture_two_arg_exception": "069bda7a21c2f9c462fb41ff6dc65589caf2497ee0ebd63b82b59a439d8fc52c",
    "log_error_of_dict": "fff24ecce9f5ff23419de728379a3cbb3ccba356ea603e736f1138b5a21ebb17",
    "log_error_of_exception": "98662af7bccb9276e5c99cc4616ce69e49923e0111234308b918b0c81f000c62",
    "log_error_of_list": "7efe5fd369871dec1864501755ff23f0fba8e6b188358dfeb74ec0e3c725a422",
    "log_error_of_text": "6fa34286eced08cae14633abcdd62a7e68c070834f1af5a611acf257b4bbcade",
    "log_error_of_unraised_exception": "98662af7bccb9276e5c99cc4616ce69e49923e0111234308b918b0c81f000c62",
    "log_error_with_dict_argument": "3c8d1f0131f21c9d5fb7965fa546b69dbf437f5083c5489c50715cbf7a83a8ce",
    "log_error_with_two_arguments": "157ba37cb84699408cc5182fac4ae2f0b9aed2b791dec803aadffd362ce3ac6d",
    "log_exception_of_dict_exception": "5c3288566d5e96cc481c66fd386a9338b7704c013457769549e8c76f4a0fdd73",
    "log_exception_of_exception": "f0a444abfbccc91a770a46736dc3e5bde58726f1d7608f7f3a83cc9f7c000f26",
    "log_exception_of_text": "953a537e9d5d43f3dc1c6b280ef798dee6b0d35eaec57b9d96aac5f3d5fe6bfe",
}

#: Inputs whose 0.5.2 fingerprint was taken over a secret's own text, and why.
CHANGED = {
    # {'password': "it's"}: a quoted value with a quote inside is not read as
    # a payload value by the normaliser, so the secret itself was hashed.
    "capture_quoted_secret_exception": "07b101454fb99c7f089722892620d82ea4fee60cae5e9a49425b2b38728471c4",
}

SECRET = "hunter2"


def _run(name, settings):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-orders", "RATE_LIMIT": 1000, "NOTIFY": "none"}
    logger = logging.getLogger("orders.payments")
    logger.propagate = False
    logger.handlers = [AlertsLogHandler()]
    try:
        fingerprint_cases.run(name, capture, logger)
        assert stapel_alerts.flush(5) is True
    finally:
        logger.handlers = []
        logger.propagate = True
    return Issue.objects.get(), ErrorEvent.objects.get()


def test_the_table_covers_every_case():
    assert set(FINGERPRINTS_052) | set(CHANGED) == set(fingerprint_cases.cases())


@pytest.mark.parametrize("name", sorted(FINGERPRINTS_052))
def test_the_fingerprint_is_the_one_0_5_2_took(name, settings):
    issue, event = _run(name, settings)
    assert issue.fingerprint == FINGERPRINTS_052[name], event.message
    assert SECRET not in event.message and SECRET not in event.trace


@pytest.mark.parametrize("name", sorted(CHANGED))
def test_a_fingerprint_taken_over_a_secret_changes(name, settings):
    issue, event = _run(name, settings)
    assert issue.fingerprint != CHANGED[name]
    assert "it's" not in event.message and "it's" not in event.trace


@pytest.mark.parametrize(
    "value",
    [
        {"a": 1, "b": [1, 2.5, None, True], "c": (1,), "d": set(), "e": frozenset({3})},
        [b"x", "it's", {"k": {"n": {}}}, ()],
        ValueError("x", {"a": 1}),
        {"when": __import__("datetime").date(2026, 12, 23), "id": __import__("uuid").UUID(int=1)},
    ],
)
def test_safe_repr_is_repr_when_nothing_is_secret(value):
    from stapel_alerts import redaction

    assert redaction.safe_repr(value) == repr(value)
    assert redaction.safe_str(value) == str(value)


def test_safe_repr_masks_by_key_name_and_survives_a_cycle():
    from stapel_alerts import redaction

    loop = {"password": "p", "otp": 12, "pair": ["token", "t"]}
    loop["self"] = loop
    assert redaction.safe_repr(loop) == (
        "{'password': '***', 'otp': <int>, 'pair': ['token', '***'], 'self': {...}}"
    )


def test_a_logged_mapping_argument_is_masked_under_every_conversion(settings):
    settings.STAPEL_ALERTS = {"SERVICE": "svc-orders", "RATE_LIMIT": 1000, "NOTIFY": "none"}
    logger = logging.getLogger("orders.mapping")
    logger.propagate = False
    logger.handlers = [AlertsLogHandler()]
    try:
        logger.error("user %(name)s with %(password)s", {"name": "ann", "password": SECRET})
        logger.error("as repr %r", {"password": SECRET})
        assert stapel_alerts.flush(5) is True
    finally:
        logger.handlers = []
        logger.propagate = True
    assert sorted(ErrorEvent.objects.values_list("message", flat=True)) == [
        "as repr {'password': '***'}",
        "user ann with ***",
    ]

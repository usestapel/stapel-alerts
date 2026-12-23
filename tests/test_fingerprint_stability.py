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
    "capture_class": "241aa05d3b1e00eaaa3122936414ab84ea9f8a27d27b0218777af407a759bbd0",
    "capture_class_argument_exception": "dd63cc5ab1a9100fb2ba6069bc4069deadce36dc2c411e4c0893cc248a822b3f",
    "capture_dataclass": "9025a225cb5f2068efe8d2cddbcb3fe716c83caf0a47a98b03399b2cac901beb",
    "capture_dataclass_argument_exception": "5d5bb7dc781fe2658bd8a8813633e4a82d0b242dbeda4128fb148156dfce7895",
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
    "log_class_argument_email": "2ac1bc8cc88f80bd0f854d2511f0f7807248c16cd1f816b8a42b2ef87a9979ad",
    "log_class_argument_payment": "10ef3a77f819aed20311af29b6e6bcd0fafdba42074f409c6e91687f94ec3a7d",
    "log_class_argument_repr": "10ef3a77f819aed20311af29b6e6bcd0fafdba42074f409c6e91687f94ec3a7d",
    "log_dataclass_argument": "50ca0adc6ef561da02fc36e72c338ae6ba5dbecc46974521e25faaa53aa8b54b",
    "log_defaultdict_argument": "f6a90c9a1b0858a8c9504fb65bea1427e789ce61e320ed54428171d9a9698ca8",
    "log_deque_argument": "8031dc0a93713e3e7dc30ce0c6add78a6ebf4608a2de328c27f2f6cacd1bd0c5",
    "log_dict_items_argument": "c396328b329770530b6be034abb0a325efb46ce043c0cca18a5cd5da7313c00b",
    "log_dict_keys_argument": "1d5a31da468bf157b4caf865aa151b7c6674b5b9274d2cc9c1075ba9b0273d16",
    "log_dict_values_argument": "2995ac01548aff62c7e4dd9608e88eac4ed21aa121167c3d986c814f903eebae",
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
    "log_function_argument_paid": "036515ec1d202365f65c51dcccaeb1f15d9e8c0e4f614f02079472d1dc0396a6",
    "log_function_argument_refunded": "626b3be4e9aed93cba478425558b1c64b10b0b5770605b349dc27b823e8d31a2",
    "log_list_of_classes_argument": "7e8cd7d6a57fdf4c82436425a276da2966dc01c8181efe15446ea329fedfda4e",
    "log_method_wrapper_argument": "156d4f13819b77ac7f7d79df07a47616db08dc44983ebca63090887873a5861f",
    "log_namedtuple_argument": "e80922e444743d56c564809f219521ce535a72494d01dab5107f0d309cdf31af",
    "log_ordered_dict_argument": "c71569fcc212ff7b61c5b7c89a90b5a3a1c07cbcb6e529dad39c8eed6b72c1c3",
    "log_own_repr_argument": "039e99a660d3cc1b03a0bbe363425e18821e161221f57e5444b6c7beddec81a0",
    "log_secret_ordered_dict_argument": "23acc25f2906727ee56beb769baed0308e9fc381d7bf63c30ca6e60d75173997",
}

#: Python 3.11's ``OrderedDict`` repr is ``OrderedDict([(k, v)])``, 3.12's
#: ``OrderedDict({k: v})``: 0.5.2 took another fingerprint on 3.11, and so
#: does this release.
FINGERPRINTS_052_PY311 = {
    "log_ordered_dict_argument": "c235c04699c3e4a9e2db1a481d64a1e8b52c39b68abca161461090f073b48d77",
}

#: On 3.11 0.5.2 printed ``OrderedDict([('password', 'hunter2')])``: a pair,
#: which the normaliser does not read as a payload value, so the secret
#: itself was hashed there (on 3.12+ it is a dict and was not).
CHANGED_PY311 = {
    "log_secret_ordered_dict_argument": "cd7af700218e5f098761cdf3f69a7e84e932f86d59c190b262f5027898e14175",
}

#: Inputs whose 0.5.2 fingerprint was taken over a secret's own text, and why.
CHANGED = {
    # {'password': "it's"}: a quoted value with a quote inside is not read as
    # a payload value by the normaliser, so the secret itself was hashed.
    "capture_quoted_secret_exception": "07b101454fb99c7f089722892620d82ea4fee60cae5e9a49425b2b38728471c4",
    # Login(user='bob', password='hunter2'): the normaliser reads no
    # ``name=value`` as a payload value; the password is masked now.
    "log_secret_dataclass_argument": "710165d7228809407c9478ba2ab8b7747a2a2721a19cb42aa6835ec9f4ad889b",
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
    import sys

    expected = FINGERPRINTS_052[name]
    issue, event = _run(name, settings)
    if sys.version_info < (3, 12) and name in CHANGED_PY311:
        assert issue.fingerprint != CHANGED_PY311[name]
        assert SECRET not in event.message and SECRET not in event.trace
        return
    if sys.version_info < (3, 12):
        expected = FINGERPRINTS_052_PY311.get(name, expected)
    assert issue.fingerprint == expected, event.message
    assert SECRET not in event.message and SECRET not in event.trace


@pytest.mark.parametrize("name", sorted(CHANGED))
def test_a_fingerprint_taken_over_a_secret_changes(name, settings):
    issue, event = _run(name, settings)
    assert issue.fingerprint != CHANGED[name]
    for secret in ("it's", SECRET):
        assert secret not in event.message and secret not in event.trace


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


def test_two_classes_logged_by_one_line_are_two_issues(settings):
    """``logger.error("handler %s failed", cls)`` names the class, as 0.5.2
    printed it: two handlers that fail are two issues."""
    settings.STAPEL_ALERTS = {"SERVICE": "svc-orders", "RATE_LIMIT": 1000, "NOTIFY": "none"}
    logger = logging.getLogger("orders.payments")
    logger.propagate = False
    logger.handlers = [AlertsLogHandler()]
    try:
        fingerprint_cases.run("log_class_argument_payment", capture, logger)
        fingerprint_cases.run("log_class_argument_email", capture, logger)
        assert stapel_alerts.flush(5) is True
    finally:
        logger.handlers = []
        logger.propagate = True
    assert sorted(Issue.objects.values_list("count", flat=True)) == [1, 1]
    assert sorted(ErrorEvent.objects.values_list("message", flat=True)) == [
        "handler <class 'orders.payments.EmailHandler'> failed",
        "handler <class 'orders.payments.PaymentHandler'> failed",
    ]


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            __import__("collections").OrderedDict(password=SECRET, n=1),
            "OrderedDict({'password': '***', 'n': 1})"
            if __import__("sys").version_info >= (3, 12)
            else "OrderedDict([('password', '***'), ('n', 1)])",
        ),
        (__import__("collections").defaultdict(int, otp=123456), "defaultdict(<class 'int'>, {'otp': <int>})"),
        (__import__("collections").deque([("token", SECRET)], maxlen=2), "deque([('token', '***')], maxlen=2)"),
        ({"password": SECRET, "n": 1}.values(), "dict_values(['***', 1])"),
        ({"password": SECRET}.items(), "dict_items([('password', '***')])"),
        (
            __import__("collections").OrderedDict({("user", "password"): SECRET}),
            "OrderedDict({('user', 'password'): '***'})"
            if __import__("sys").version_info >= (3, 12)
            else "OrderedDict([(('user', 'password'), '***')])",
        ),
    ],
)
def test_a_standard_container_is_walked_and_masked(value, expected):
    from stapel_alerts import redaction

    assert redaction.safe_repr(value) == expected


def test_an_own_repr_is_kept_with_named_secrets_masked():
    from stapel_alerts import redaction

    class Conn:
        def __repr__(self):
            return f"Conn(host='db', password='{SECRET}', token=SecretStr('{SECRET}'), pin=1234)"

    assert redaction.safe_repr([Conn()]) == (
        "[Conn(host='db', password='***', token='***', pin=1234)]"
    )

    class Wrapper:
        def __repr__(self):
            return f"Wrapper({{'user': 'bob', 'password': '{SECRET}', 'otp': 123456}})"

    assert redaction.safe_repr(Wrapper()) == "Wrapper({'user': 'bob', 'password': '***', 'otp': <int>})"

    class Opaque:
        def __repr__(self):
            return f"<Opaque postgres://u:{SECRET}@db>"

    # The documented limit: a secret a repr prints under no name is kept.
    assert SECRET in redaction.safe_repr(Opaque())


def test_a_repr_that_raises_is_its_type_name():
    from stapel_alerts import redaction

    class Broken:
        def __repr__(self):
            raise RuntimeError("no")

    assert redaction.safe_repr({"a": Broken()}) == "{'a': <Broken>}"

"""``redaction.mask_text``: what an own repr's text has masked, and what not.

The documented limits (CHANGELOG "Known limits", MODULE.md "What is
redacted") are pinned here one by one, so the docs and the code cannot drift.
"""
import time

import pytest

from stapel_alerts.redaction import mask_text


@pytest.mark.parametrize(
    "text, masked",
    [
        ("Conn(password='a, b', host='db')", "Conn(password='***', host='db')"),
        ('Conn(password="a b) c", host=1)', "Conn(password='***', host=1)"),
        ("Conn(password='it\\'s', x=1)", "Conn(password='***', x=1)"),
        ("Conn(password=(1, 2), x=1)", "Conn(password='***', x=1)"),
        ("Conn(pin=1234)", "Conn(pin=1234)"),
        ("Conn(token=1234)", "Conn(token=<int>)"),
        ("Conn(token=None)", "Conn(token=None)"),
        ("{'password': 'x', 'user': 'bob'}", "{'password': '***', 'user': 'bob'}"),
        ("--password=x", "--password='***'"),
        ("obj.password=x y", "obj.password='***' y"),
        ("Cls.TOKEN=abc", "Cls.TOKEN='***'"),
        ("a.b.secret = s3cr3t", "a.b.secret = '***'"),
    ],
)
def test_masked(text, masked):
    assert mask_text(text) == masked


@pytest.mark.parametrize(
    "text",
    [
        "password: x",
        "Authorization: Bearer x",
        "postgres://user:s3cr3t@db/x",
        "redis://:s3cr3t@cache:6379",
        "DB_PASSWORD=s3cr3t",
        "dbPassword=s3cr3t",
        "--password s3cr3t",
        "passѡword=s3cr3t",
        "x" * 200 + ".password=s3cr3t",
    ],
)
def test_not_masked(text):
    assert mask_text(text) == text


def test_a_multi_word_value_loses_only_its_first_token():
    assert mask_text("password=s3cr3t and more") == "password='***' and more"


@pytest.mark.parametrize(
    "text",
    [
        "a-" * 50_000,
        "a--" * 33_000,
        "a." * 50_000,
        "_" * 100_000,
        "password=" + "(" * 100_000,
        "password='" + "x" * 100_000,
        "a = " * 25_000,
        ("'" + "b" * 127) * 780,
        "x=" * 50_000,
        "password=x, " * 8_000,
    ],
    ids=["dash-run", "double-dash-run", "dot-run", "underscores", "opens", "open-quote",
         "spaced-equals", "quotes", "x=-chain", "many-secrets"],
)
def test_masking_is_linear_on_adversarial_text(text):
    # At most about 0.2 s of CPU each on a laptop; a quadratic scan of
    # 100 KB takes many seconds. The bound leaves room for a traced
    # (coverage) CI run. CPU time of this thread, not wall time, so a loaded
    # machine does not fail it.
    started = time.thread_time()
    mask_text(text)
    assert time.thread_time() - started < 2.0

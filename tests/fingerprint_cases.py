"""Inputs whose fingerprint must not move between releases.

Each case is code compiled under a fixed file name, so its traceback reads the
same in any checkout, venv or release: the fingerprint depends on the service,
the exception class, the top frame (path and function, never the line) and
the normalised message, and nothing here depends on where the suite runs.

``run(name, capture, logger)`` performs one case. The same module is run
against a released version to produce the expected values.
"""

FILENAME = "/srv/app/orders/payments.py"

SOURCE = '''
def charge_plain():
    raise ValueError("boom")


def charge_dict():
    raise ValueError({"order": 42, "password": "hunter2"})


def charge_list():
    raise ValueError(["order", 42])


def charge_two_args():
    raise ValueError("bad order", {"order": 42})


def charge_tuple_value():
    raise ValueError({"ids": (1, 2), "state": None, "ok": True})


def charge_nested():
    raise ValueError({"user": {"id": 7, "password": "hunter2"}, "n": 1})


def charge_chained():
    try:
        raise KeyError("inner")
    except KeyError as inner:
        raise ValueError({"order": 42}) from inner


def charge_quoted_secret():
    raise ValueError({"password": "it's"})


def charge_number_secret():
    raise ValueError({"otp": 123456, "order": 42})


CASES = {}


def case(fn):
    CASES[fn.__name__] = fn
    return fn


def _caught(raiser):
    try:
        raiser()
    except Exception as exc:
        return exc


@case
def log_exception_of_exception(capture, logger):
    try:
        charge_plain()
    except ValueError as exc:
        logger.exception(exc)


@case
def log_error_of_exception(capture, logger):
    try:
        charge_plain()
    except ValueError as exc:
        logger.error(exc)


@case
def log_error_of_unraised_exception(capture, logger):
    logger.error(ValueError("boom"))


@case
def log_exception_of_text(capture, logger):
    try:
        charge_plain()
    except ValueError:
        logger.exception("charge failed")


@case
def log_error_of_text(capture, logger):
    logger.error("charge failed for order %s", 42)


@case
def log_error_of_dict(capture, logger):
    logger.error({"order": 42, "password": "hunter2"})


@case
def log_error_of_list(capture, logger):
    logger.error(["order", 42])


@case
def log_error_with_dict_argument(capture, logger):
    logger.error("payload %s", {"order": 42, "password": "hunter2"})


@case
def log_error_with_two_arguments(capture, logger):
    logger.error("payload %s for %r", {"order": 42}, ("a", 1))


@case
def log_exception_of_dict_exception(capture, logger):
    try:
        charge_dict()
    except ValueError as exc:
        logger.exception(exc)


@case
def capture_plain_exception(capture, logger):
    capture(_caught(charge_plain))


@case
def capture_dict_exception(capture, logger):
    capture(_caught(charge_dict))


@case
def capture_list_exception(capture, logger):
    capture(_caught(charge_list))


@case
def capture_two_arg_exception(capture, logger):
    capture(_caught(charge_two_args))


@case
def capture_tuple_value_exception(capture, logger):
    capture(_caught(charge_tuple_value))


@case
def capture_nested_exception(capture, logger):
    capture(_caught(charge_nested))


@case
def capture_chained_exception(capture, logger):
    capture(_caught(charge_chained))


@case
def capture_quoted_secret_exception(capture, logger):
    capture(_caught(charge_quoted_secret))


@case
def capture_number_secret_exception(capture, logger):
    capture(_caught(charge_number_secret))


@case
def capture_dict(capture, logger):
    capture({"order": 42, "password": "hunter2"})


@case
def capture_list(capture, logger):
    capture(["order", 42])


@case
def capture_text(capture, logger):
    capture("charge failed")
'''


def cases() -> dict:
    namespace: dict = {"__name__": "orders.payments"}
    exec(compile(SOURCE, FILENAME, "exec"), namespace)
    return namespace["CASES"]


def run(name: str, capture, logger) -> None:
    cases()[name](capture, logger)

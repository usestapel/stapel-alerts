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
import collections
import dataclasses


class PaymentHandler:
    pass


class EmailHandler:
    pass


def on_paid():
    pass


def on_refunded():
    pass


class Response:
    def __init__(self, status):
        self.status = status

    def __repr__(self):
        return f"<Response [{self.status}]>"


@dataclasses.dataclass
class Order:
    id: int
    state: str


@dataclasses.dataclass
class Login:
    user: str
    password: str


Point = collections.namedtuple("Point", "x y")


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


@case
def log_class_argument_payment(capture, logger):
    logger.error("handler %s failed", PaymentHandler)


@case
def log_class_argument_email(capture, logger):
    logger.error("handler %s failed", EmailHandler)


@case
def log_class_argument_repr(capture, logger):
    logger.error("handler %r failed", PaymentHandler)


@case
def log_function_argument_paid(capture, logger):
    logger.error("callback %s failed", on_paid)


@case
def log_function_argument_refunded(capture, logger):
    logger.error("callback %s failed", on_refunded)


@case
def log_method_wrapper_argument(capture, logger):
    logger.error("callback %s failed", PaymentHandler().__init__)


@case
def log_own_repr_argument(capture, logger):
    logger.error("upstream %s", Response(500))


@case
def log_dataclass_argument(capture, logger):
    logger.error("order %s", Order(7, "paid"))


@case
def log_namedtuple_argument(capture, logger):
    logger.error("at %s", Point(1, 2))


@case
def log_list_of_classes_argument(capture, logger):
    logger.error("handlers %s", [PaymentHandler, EmailHandler])


@case
def log_ordered_dict_argument(capture, logger):
    logger.error("payload %s", collections.OrderedDict(order=42))


@case
def log_defaultdict_argument(capture, logger):
    logger.error("payload %s and %s", collections.defaultdict(int, order=42), 1)


@case
def log_deque_argument(capture, logger):
    logger.error("queue %s", collections.deque([1, 2]))


@case
def log_dict_keys_argument(capture, logger):
    logger.error("missing %s", {"order": 1}.keys())


@case
def log_dict_values_argument(capture, logger):
    logger.error("values %s", {"order": 42}.values())


@case
def log_dict_items_argument(capture, logger):
    logger.error("items %s", {"order": 42}.items())


@case
def capture_class(capture, logger):
    capture(PaymentHandler)


@case
def capture_dataclass(capture, logger):
    capture(Order(7, "paid"))


@case
def capture_class_argument_exception(capture, logger):
    capture(_caught(lambda: _raise(ValueError("bad", PaymentHandler))))


@case
def capture_dataclass_argument_exception(capture, logger):
    capture(_caught(lambda: _raise(ValueError(Order(7, "paid")))))


@case
def log_secret_dataclass_argument(capture, logger):
    logger.error("login %s", Login("bob", "hunter2"))


@case
def log_secret_ordered_dict_argument(capture, logger):
    logger.error("payload %s", collections.OrderedDict(password="hunter2"))


def _raise(exc):
    raise exc
'''


def cases() -> dict:
    namespace: dict = {"__name__": "orders.payments"}
    exec(compile(SOURCE, FILENAME, "exec"), namespace)
    return namespace["CASES"]


def run(name: str, capture, logger) -> None:
    cases()[name](capture, logger)

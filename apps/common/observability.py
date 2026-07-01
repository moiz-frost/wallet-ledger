import logging
import uuid
from contextvars import ContextVar

_correlation_id: ContextVar[str] = ContextVar("correlation_id", default="-")


def get_correlation_id():
    return _correlation_id.get()


def set_correlation_id(value):
    _correlation_id.set(value or "-")


def new_correlation_id():
    return uuid.uuid4().hex


class CorrelationIdFilter(logging.Filter):
    """Inject the current correlation id onto every log record so it appears in the formatter."""

    def filter(self, record):
        record.correlation_id = _correlation_id.get()
        return True

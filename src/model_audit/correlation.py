"""Correlation of the records produced while serving one request.

A request record and the model records the view wrote are joinable only if
they carry a shared id. The id lives in a context variable next to the ambient
actor: the middleware binds one for the duration of the request, and a job can
bind one of its own. Outside any binding there is nothing to correlate, so the
id is ``None``.

An id that comes from outside the process is not taken as given:
:func:`clean_correlation_id` decides whether a caller-supplied value reads like
an id at all.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Final
from uuid import uuid4

__all__ = [
    "MAX_CORRELATION_LENGTH",
    "clean_correlation_id",
    "correlation_context",
    "current_correlation",
    "new_correlation_id",
    "reset_correlation",
    "set_correlation",
]

_current_correlation: Final[ContextVar[str | None]] = ContextVar(
    "model_audit_correlation", default=None
)

# An id is a token, not a payload: it ends up in log lines and in columns.
MAX_CORRELATION_LENGTH: Final[int] = 128

_SAFE_CORRELATION: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._:+=/@-]+")


def new_correlation_id() -> str:
    """Return a fresh id to tie a request and its records together."""
    return uuid4().hex


def clean_correlation_id(value: object) -> str | None:
    """Return ``value`` as an id fit to carry in a record, or ``None``.

    Ids that arrive from outside the process -- a gateway header, a message
    attribute -- reach log lines and database columns, so a value is accepted
    only when it reads like a short token of unreserved characters, and is
    refused rather than trimmed otherwise. What a refusal means is up to the
    caller: binding ``None`` generates an id instead.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > MAX_CORRELATION_LENGTH:
        return None
    return candidate if _SAFE_CORRELATION.fullmatch(candidate) else None


def current_correlation() -> str | None:
    """Return the bound correlation id, or ``None`` when none is bound."""
    return _current_correlation.get()


def set_correlation(correlation: str | None = None) -> Token[str | None]:
    """Bind a correlation id, generating one when none is given.

    Returns a token for :func:`reset_correlation`.
    """
    identifier = correlation if correlation is not None else new_correlation_id()
    return _current_correlation.set(identifier)


def reset_correlation(token: Token[str | None]) -> None:
    """Restore the correlation id that was bound before ``token`` was issued."""
    _current_correlation.reset(token)


@contextmanager
def correlation_context(correlation: str | None = None) -> Iterator[str]:
    """Bind a correlation id for the duration of the block and yield it.

    The binding is context-local, with the same trade-off as the ambient
    actor's: it follows ``await`` within a task but is not inherited by threads
    or executor workers started inside the block.
    """
    identifier = correlation if correlation is not None else new_correlation_id()
    token = _current_correlation.set(identifier)
    try:
        yield identifier
    finally:
        _current_correlation.reset(token)

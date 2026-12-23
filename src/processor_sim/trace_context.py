"""Short-lived parent context for callbacks scheduled by this simulator process."""

from __future__ import annotations

from threading import Lock

_lock = Lock()
_contexts: dict[str, tuple[dict[str, str], str]] = {}


def remember_operation_context(
    operation_id: str, trace_context: dict[str, str], correlation_id: str
) -> None:
    with _lock:
        _contexts.setdefault(operation_id, (dict(trace_context), correlation_id))
        while len(_contexts) > 10_000:
            _contexts.pop(next(iter(_contexts)))


def operation_context(operation_id: str) -> tuple[dict[str, str], str] | None:
    with _lock:
        return _contexts.get(operation_id)

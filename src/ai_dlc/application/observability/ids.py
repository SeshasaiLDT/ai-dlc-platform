"""Deterministic span identifiers. No imports, so any layer may use it.

A span that describes persisted state derives its ID from that state. A worker that
resumes an execution after a restart therefore produces the *same* IDs as the worker
that started it, and the trace continues instead of forking.
"""

from hashlib import sha256


def span_id(trace_id: str, *parts: object) -> str:
    return sha256("\0".join((trace_id, *map(str, parts))).encode()).hexdigest()[:16]


def execution_span_id(trace_id: str, execution_id: str) -> str:
    return span_id(trace_id, "execution", execution_id)


def attempt_span_id(trace_id: str, step_task_id: str, attempt: int) -> str:
    return span_id(trace_id, "attempt", step_task_id, attempt)

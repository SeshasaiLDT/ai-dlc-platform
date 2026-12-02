"""Validated execution transitions shared by every ExecutionRepository adapter.

These are the AIDLC-57 rules, unchanged. An adapter supplies atomicity (a SQLite
transaction, a DynamoDB conditional write); the rules decide what a write may do.
"""

from datetime import timedelta

from ai_dlc.application.planning import PlanError

from .recovery_models import ExecutionRecord

EXECUTION_TRANSITIONS = {
    "queued": {"queued", "active"},
    "active": {"active", "succeeded", "partial", "failed", "uncertain", "cancelled"},
    "partial": {"partial", "active"},
    "failed": {"failed", "active"},
    "uncertain": {"uncertain", "active"},
    "succeeded": {"succeeded"},
    "cancelled": {"cancelled"},
}
STEP_TRANSITIONS = {
    "queued": {"queued", "active", "blocked", "cancelled", "failed"},
    "active": {"active", "succeeded", "failed", "uncertain", "cancelled"},
    "failed": {"failed", "active", "cancelled"},
    "blocked": {"blocked", "active", "cancelled", "failed"},
    "uncertain": {"uncertain", "succeeded", "failed", "cancelled"},
    "succeeded": {"succeeded"},
    "cancelled": {"cancelled"},
}
IMMUTABLE_FIELDS = (
    "execution_id",
    "plan_id",
    "initiative_id",
    "principal_id",
    "provider",
    "idempotency_key",
    "request_id",
    "correlation_id",
    "trace_id",
    "created_at",
    "deadline",
    "policy",
)
TERMINAL_STATES = frozenset({"succeeded", "cancelled"})


def claim_change(old: ExecutionRecord, token: str, now, seconds: float) -> ExecutionRecord:
    if old.state in TERMINAL_STATES:
        raise PlanError("execution_conflict")
    if old.claim_token == token and old.lease_until <= now:
        raise PlanError("execution_conflict")
    if old.claim_token and old.lease_until > now and old.claim_token != token:
        raise PlanError("execution_busy")
    return old.model_copy(
        update={
            "claim_token": token,
            "lease_until": now + timedelta(seconds=seconds),
            "revision": old.revision + 1,
            "updated_at": now,
        }
    )


def save_change(old: ExecutionRecord, record: ExecutionRecord, token: str, now) -> ExecutionRecord:
    if old.claim_token != token or old.lease_until <= now or old.revision != record.revision:
        raise PlanError("execution_conflict")
    if record.state not in EXECUTION_TRANSITIONS[old.state]:
        raise PlanError("execution_conflict")
    if any(getattr(old, key) != getattr(record, key) for key in IMMUTABLE_FIELDS):
        raise PlanError("execution_conflict")
    # Completed outputs cannot be overwritten by stale workers or retries.
    for before, after in zip(old.steps, record.steps, strict=True):
        if before.step_id != after.step_id or before.task_id != after.task_id:
            raise PlanError("execution_conflict")
        if len(after.attempts) < len(before.attempts):
            raise PlanError("execution_conflict")
        immutable_count = len(before.attempts) - (
            1 if before.state in {"active", "uncertain"} else 0
        )
        if after.attempts[:immutable_count] != before.attempts[:immutable_count]:
            raise PlanError("execution_conflict")
        if before.state == "succeeded" and before != after:
            raise PlanError("execution_conflict")
        if after.state not in STEP_TRANSITIONS[before.state]:
            raise PlanError("execution_conflict")
    return record.model_copy(
        update={
            "revision": old.revision + 1,
            "updated_at": now,
            "cancel_requested": old.cancel_requested or record.cancel_requested,
        }
    )


def cancel_change(old: ExecutionRecord, now) -> ExecutionRecord:
    """Returns ``old`` itself when there is nothing to record."""
    if old.state in TERMINAL_STATES or old.cancel_requested:
        return old
    return old.model_copy(
        update={
            "cancel_requested": True,
            "cancellation": "requested",
            "updated_at": now,
            "revision": old.revision + 1,
        }
    )

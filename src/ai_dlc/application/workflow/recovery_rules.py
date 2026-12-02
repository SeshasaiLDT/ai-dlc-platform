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


MAX_BACKOFF_SECONDS = 300
# Why a failed step will not be dispatched again. "ready" and "backoff" are the only
# decisions under which another attempt is still permitted.
RetryDecision = str
RETRY_PERMITTED = frozenset({"ready", "backoff"})


def effective_deadline(record: ExecutionRecord, policy):
    """The stored deadline, tightened by the policy in force now. Never loosened."""
    return min(record.deadline, record.created_at + timedelta(seconds=policy.execution_seconds))


def effective_max_attempts(record: ExecutionRecord, policy) -> int:
    return min(record.policy.max_attempts, policy.max_attempts)


def backoff_seconds(record: ExecutionRecord, policy, attempt_number: int) -> float:
    return min(
        MAX_BACKOFF_SECONDS,
        max(record.policy.backoff_seconds, policy.backoff_seconds) * 2 ** (attempt_number - 1),
    )


def retry_decision(
    record: ExecutionRecord,
    item,
    *,
    now,
    policy,
    max_delegations: int,
    capability: str | None = None,
) -> RetryDecision:
    """Whether a failed step may be dispatched again, and if not, why.

    This is the single rule used both by `RecoveryService.resume` to decide a retry and by
    the task projection to decide whether a task is still waiting for one. `policy` is the
    trusted policy in force now; the stored policy and deadline also bind, so the tighter
    of the two always wins. An attempt's `retry_eligible` flag records what was true when
    it finished; it is necessary but not sufficient.
    """
    last = item.attempts[-1] if item.attempts else None
    if last is None or not last.retry_eligible or last.retry_at is None:
        return "not_retryable"
    error = item.result.error if item.result is not None else None
    if capability is None and item.result is not None:
        capability = item.result.capability.value
    if (
        error is not None
        and error.code == "remote_execution_failed"
        and capability not in policy.retry_safe_capabilities
    ):
        return "not_retry_safe"
    deadline = effective_deadline(record, policy)
    if now >= deadline:
        return "deadline_exceeded"
    if len(item.attempts) >= effective_max_attempts(record, policy):
        return "attempts_exhausted"
    if sum(len(step.attempts) for step in record.steps) >= max_delegations:
        return "delegation_budget_exceeded"
    finished = last.finished_at or last.started_at
    retry_at = max(
        last.retry_at,
        finished + timedelta(seconds=backoff_seconds(record, policy, last.number)),
    )
    if retry_at >= deadline:
        # The backoff outlasts the execution: the retry can never be dispatched.
        return "deadline_exceeded"
    return "backoff" if now < retry_at else "ready"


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

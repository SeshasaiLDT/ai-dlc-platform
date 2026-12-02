"""What changed between two committed versions of an execution record.

Shared by tracing and metrics so both describe the same persisted transitions.
"""

from collections.abc import Iterator


def step_transitions(before, after) -> Iterator[tuple[str, object, object]]:
    """Yield (kind, step, attempt) with kind one of: attempt, reconcile, decided.

    attempt   the step's latest attempt received its first outcome
    reconcile an uncertain attempt's real outcome was learned later
    decided   blocked / failed / cancelled without a new dispatch
    """
    for old, new in zip(before.steps, after.steps, strict=False):
        if old == new:
            continue
        last = new.attempts[-1] if new.attempts else None
        prior = (
            old.attempts[len(new.attempts) - 1]
            if last is not None and len(old.attempts) >= len(new.attempts)
            else None
        )
        if (
            last is not None
            and last.outcome != "active"
            and (prior is None or prior.outcome == "active")
        ):
            yield "attempt", new, last
        elif last is not None and prior is not None and prior.outcome != last.outcome:
            yield "reconcile", new, last
        elif new.state != old.state and new.state in {"blocked", "failed", "cancelled"}:
            yield "decided", new, last


def pass_ended(before, after) -> bool:
    return before.claim_token is not None and after.claim_token is None

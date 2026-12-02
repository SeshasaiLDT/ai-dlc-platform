"""Bounded iteration (AIDLC-74): resolve effective limits and meter one agent run.

Every loop an agent can run is metered here: model reasoning steps, tool calls, output repair
attempts and verification review rounds. The governor also stops the run on a deadline or a
cancellation and recognises a loop that keeps asking for the same thing. It never extends a limit,
and a request can only lower the trusted configuration.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum

from pydantic import JsonValue

from ai_dlc.application.agent_harness import AgentContext

from .contracts import IterationSummary, LimitKind, RequestedLimits
from .settings import IterationLimits


class LimitOverrideError(ValueError):
    """A request asked for more than trusted configuration allows."""


def resolve_limits(
    trusted: IterationLimits, requested: RequestedLimits, *, review_ceiling: int | None = None
) -> IterationLimits:
    """Effective limits: trusted values, lowered (never raised) by the request."""
    values = trusted.model_dump()
    if review_ceiling is not None:
        # The initiative's review policy bounds review rounds whatever the agent config says.
        values["max_review_rounds"] = min(values["max_review_rounds"], review_ceiling)
    for field in ("max_reasoning_steps", "max_tool_calls", "max_repair_attempts"):
        asked = getattr(requested, field)
        if asked is None:
            continue
        if asked > values[field]:
            raise LimitOverrideError(field)
        values[field] = asked
    return IterationLimits(**values)


class ToolAdmission(StrEnum):
    ALLOWED = "allowed"
    DUPLICATE = "duplicate"  # identical to an earlier call: serve the recorded result
    STOP = "stop"  # a limit, deadline or cancellation applies


def call_digest(name: str, arguments: dict[str, JsonValue]) -> str:
    canonical = json.dumps([name, arguments], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class LoopGovernor:
    """One run's counters. Not shared across runs; holds no wall-clock state of its own."""

    def __init__(
        self,
        limits: IterationLimits,
        context: AgentContext,
        *,
        clock: Callable[[], datetime],
        review_round: int = 0,
        reserve_tools: int = 0,
    ) -> None:
        self.limits = limits
        # Tool calls withheld from the model loop for mandatory runtime I/O (see GovernedIO).
        self.reserve_tools = reserve_tools
        self._context = context
        self._clock = clock
        self.reasoning_steps = 0
        self.tool_calls = 0
        self.repair_attempts = 0
        self.review_round = review_round
        self.exhausted: LimitKind | None = None
        self._seen: dict[str, int] = {}

    # -- stop conditions -------------------------------------------------------------------

    def interrupted(self) -> LimitKind | None:
        """Cancellation wins over a deadline; both end the run immediately."""
        if self._context.cancellation_requested:
            return self._stop("cancelled")
        deadline = self._context.deadline
        if deadline is not None and deadline <= self._clock():
            return self._stop("deadline")
        return None

    def _stop(self, kind: LimitKind) -> LimitKind:
        if self.exhausted is None:
            self.exhausted = kind
        return self.exhausted

    # -- meters ----------------------------------------------------------------------------

    def begin_reasoning(self) -> LimitKind | None:
        stopped = self.interrupted()
        if stopped is not None:
            return stopped
        if self.reasoning_steps >= self.limits.max_reasoning_steps:
            return self._stop("reasoning_steps")
        self.reasoning_steps += 1
        return None

    def begin_tool(self, name: str, arguments: dict[str, JsonValue]) -> ToolAdmission:
        """Count a tool call. A repeat is served from the record, then ends the run."""
        if self.interrupted() is not None:
            return ToolAdmission.STOP
        digest = call_digest(name, arguments)
        repeats = self._seen.get(digest)
        if repeats is not None:
            if repeats >= self.limits.max_repeated_calls:
                self._stop("repeated_call")
                return ToolAdmission.STOP
            self._seen[digest] = repeats + 1
            return ToolAdmission.DUPLICATE
        if self.tool_calls >= self.limits.max_tool_calls - self.reserve_tools:
            self._stop("tool_calls")
            return ToolAdmission.STOP
        self.tool_calls += 1
        self._seen[digest] = 0
        return ToolAdmission.ALLOWED

    def begin_io(self) -> LimitKind | None:
        """Count one mandatory runtime operation against the full tool budget.

        Unlike a model-requested call it is never de-duplicated and may use the reserved share.
        """
        stopped = self.interrupted()
        if stopped is not None:
            return stopped
        if self.tool_calls >= self.limits.max_tool_calls:
            return self._stop("tool_calls")
        self.tool_calls += 1
        return None

    def content_changed(self) -> None:
        """A write changed the world: earlier read/run results no longer answer a repeat.

        Without this, re-running the build after a later patch would be served the stale earlier
        result as a "duplicate". Tool-call and loop budgets are unaffected.
        """
        self._seen.clear()

    def begin_repair(self) -> LimitKind | None:
        stopped = self.interrupted()
        if stopped is not None:
            return stopped
        if self.repair_attempts >= self.limits.max_repair_attempts:
            return self._stop("repair_attempts")
        self.repair_attempts += 1
        return None

    def review_round_allowed(self) -> bool:
        """A revision after verification feedback is round ``review_round + 1``."""
        if self.review_round >= self.limits.max_review_rounds:
            self._stop("review_rounds")
            return False
        return True

    def summary(self) -> IterationSummary:
        return IterationSummary(
            reasoning_steps=self.reasoning_steps,
            tool_calls=self.tool_calls,
            repair_attempts=self.repair_attempts,
            review_round=self.review_round,
            max_reasoning_steps=self.limits.max_reasoning_steps,
            max_tool_calls=self.limits.max_tool_calls,
            max_repair_attempts=self.limits.max_repair_attempts,
            max_review_rounds=self.limits.max_review_rounds,
            exhausted=self.exhausted,
        )

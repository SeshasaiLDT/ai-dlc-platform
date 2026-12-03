"""One bounded path for the runtime's own I/O during preparation and conclusion.

A capability may need to read an artifact before the loop or read the workspace diff after it.
Those operations are as real as a model-requested tool call, so they go through the same
admission as the loop: the trusted ``allowed_tools`` list, the tool-call budget (with the share
reserved for them by the capability), the deadline and cancellation, the resilient executor, and a
finite wait. They are counted in the iteration summary like any other operation.

Cancellation and deadline checks happen before starting and while waiting (via the executor).
Work already running inside a thread or an external service cannot be forcibly stopped: the
await is abandoned at the timeout or cancellation, and the external operation may finish.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from ai_dlc.application.agent_harness import (
    AgentContext,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
    OperationCategory,
    OperationSpec,
    ResilientExecutor,
    ToolProvider,
)

from .contracts import LimitKind
from .limits import LoopGovernor

DEFAULT_IO_TIMEOUT_SECONDS = 30.0
_READ = OperationSpec(OperationCategory.TOOL_READ)


class IOStop(Exception):
    """A mandatory operation could not run or finish; ``kind`` says why."""

    def __init__(self, kind: LimitKind | str, code: str | None = None) -> None:
        super().__init__(str(kind))
        self.kind, self.code = kind, code or str(kind)


class GovernedIO:
    def __init__(
        self,
        *,
        tools: ToolProvider,
        executor: ResilientExecutor,
        governor: LoopGovernor,
        context: AgentContext,
        allowed: frozenset[str],
        timeout_seconds: float = DEFAULT_IO_TIMEOUT_SECONDS,
    ) -> None:
        self._tools, self._executor, self._governor = tools, executor, governor
        self._context, self._allowed, self._timeout = context, allowed, timeout_seconds
        self.stopped: LimitKind | str | None = None
        self.state: dict[str, Any] = {}  # scratch shared between prepare and conclude

    @property
    def governor(self) -> LoopGovernor:
        return self._governor

    @property
    def interrupted(self) -> bool:
        return self.stopped in ("cancelled", "deadline")

    def _admit(self, name: str, *, tool: bool) -> None:
        # Only real tools are subject to the trusted allow-list; trusted ports (artifact reader,
        # record stores) are runtime-owned but still metered, deadline-aware and finite.
        if tool and name not in self._allowed:
            self.stopped = self.stopped or "tool_not_allowed"
            raise IOStop("tool_not_allowed")
        stop = self._governor.begin_io()
        if stop is not None:
            self.stopped = self.stopped or stop
            raise IOStop(stop)

    async def tool(self, name: str, arguments: dict[str, Any]) -> ExecutionResult:
        """A governed read through the tool provider. Raises ``IOStop`` when not admitted."""
        self._admit(name, tool=True)
        try:
            result = await asyncio.wait_for(
                self._executor.run(
                    lambda _: self._tools.invoke_tool(
                        name, Invocation(input=arguments), context=self._context
                    ),
                    spec=_READ,
                    context=self._context,
                ),
                timeout=self._timeout,
            )
        except TimeoutError:
            self.stopped = self.stopped or "io_timeout"
            raise IOStop("io_timeout") from None
        if result.status is ExecutionStatus.CANCELLED:
            self.stopped = self.stopped or "cancelled"
            raise IOStop("cancelled")
        if result.status is ExecutionStatus.TIMED_OUT and self._governor.interrupted():
            self.stopped = self.stopped or self._governor.exhausted
            raise IOStop(self._governor.exhausted or "deadline")
        return result

    async def read(self, name: str, operation: Callable[[], Awaitable[Any]]) -> Any:
        """A governed read through a trusted port (artifact reader, provenance, check records)."""
        self._admit(name, tool=False)
        try:
            return await asyncio.wait_for(operation(), timeout=self._timeout)
        except TimeoutError:
            self.stopped = self.stopped or "io_timeout"
            raise IOStop("io_timeout") from None

    def failure(self, code: str) -> ExecutionResult:
        ctx = self._context
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            request_id=ctx.request_id,
            correlation_id=ctx.correlation_id,
            trace_id=ctx.trace_id,
            error=ExecutionError(code=code, message=code.replace("_", " ")),
        )

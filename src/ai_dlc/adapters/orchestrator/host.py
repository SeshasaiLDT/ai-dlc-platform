"""AgentCore HTTP contract host with an explicitly composed application service."""

import importlib
import json
import os
from dataclasses import dataclass
from typing import Literal
from uuid import uuid4

from pydantic import ValidationError

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authentication import AuthenticationService, BearerCredential
from ai_dlc.application.observability.ids import execution_span_id
from ai_dlc.application.orchestrator.service import Orchestrator, SingleAgentRequest
from ai_dlc.application.planning import PlanError, PlanningRequest, PlanningService
from ai_dlc.application.workflow.executor import ExecutePlanRequest, WorkflowExecutor
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.application.workflow.recovery_models import (
    ExecutionRequest,
    StartExecution,
    public_execution,
)

from .operations import OPERATIONS, dispatch

_OPERATION_NAMES = frozenset(OPERATIONS) | {
    "invoke",
    "plan",
    "execute_plan",
    "start_execution",
    "execution_status",
    "resume_execution",
    "cancel_execution",
}


class PlanInvocation(ContractModel):
    operation: Literal["plan"]
    request: PlanningRequest


class ExecuteInvocation(ContractModel):
    operation: Literal["execute_plan"]
    request: ExecutePlanRequest


class StartInvocation(ContractModel):
    operation: Literal["start_execution"]
    request: StartExecution


class ControlInvocation(ContractModel):
    operation: Literal["execution_status", "resume_execution", "cancel_execution"]
    request: ExecutionRequest


@dataclass(frozen=True)
class Dependencies:
    authentication: AuthenticationService
    orchestrator: Orchestrator
    planning: PlanningService | None = None
    executor: WorkflowExecutor | None = None
    recovery: RecoveryService | None = None
    # Epic AIDLC-8 operational services; each absent service answers 503 for its operations.
    workspaces: object | None = None
    tasks: object | None = None
    artifacts: object | None = None
    traces: object | None = None
    metrics: object | None = None
    # AuditQueryService: read-only. No operation changes or removes an audit event.
    audit: object | None = None
    # Epic AIDLC-10 console services (ai_dlc.application.console); each absent one answers 503.
    access: object | None = None
    routing: object | None = None
    approval_review: object | None = None
    administration: object | None = None
    # Connections and model configuration (console.connections / console.models), and the
    # platform-scoped audit view. Each absent one answers 503.
    connections: object | None = None
    models: object | None = None
    platform_audit: object | None = None
    status: object | None = None
    # Optional Tracer: one `api.request` span per authenticated invocation.
    tracer: object | None = None


class RuntimeApp:
    def __init__(self, dependencies: Dependencies):
        self.dependencies = dependencies

    def _trace(self, started, operation, initiative, status, body) -> list:
        """Emit the API span and return correlation headers. Identifiers are server issued."""
        request_id = uuid4().hex
        headers = [(b"x-request-id", request_id.encode())]
        tracer = self.dependencies.tracer
        if tracer is None or started is None:
            return headers
        try:
            ok = status == 200 and isinstance(body, dict)
            execution = body.get("execution") if ok else None
            source = execution if isinstance(execution, dict) else body if ok else {}
            trace_id, execution_id = source.get("trace_id"), source.get("execution_id")
            known = isinstance(trace_id, str) and isinstance(execution_id, str)
            span = tracer.emit(
                trace_id=trace_id if known else uuid4().hex,
                span_id=uuid4().hex[:16],
                # Shown under the execution it acted on, when there is one.
                parent_span_id=execution_span_id(trace_id, execution_id) if known else None,
                name="api.request",
                kind="api",
                start=started,
                end=max(started, tracer.now()),
                status="ok" if status < 400 else "error",
                error_code=body.get("error") if isinstance(body, dict) else None,
                # Request fields describe the call only once it has been authorized.
                initiative_id=initiative if ok else None,
                correlation_id=source.get("correlation_id") if known else None,
                request_id=request_id,
                execution_id=execution_id if known else None,
                attributes={"operation": operation, "http_status": status},
            )
            if span is not None:
                headers.append((b"x-trace-id", span.trace_id.encode()))
        except Exception:  # noqa: S110 - telemetry must not affect the response
            pass
        return headers

    async def __call__(self, scope, receive, send):
        status, body = 404, {"error": "not_found"}
        if scope["type"] != "http":
            return
        tracer = self.dependencies.tracer
        started, operation, initiative = None, "unknown", None
        if scope["path"] == "/ping" and scope["method"] == "GET":
            status, body = 200, {"status": "Healthy"}
        elif scope["path"] == "/invocations" and scope["method"] == "POST":
            try:
                headers = dict(scope.get("headers", []))
                header = headers.get(b"authorization", b"").decode()
                if not header.startswith("Bearer "):
                    raise ValueError("missing credential")
                principal = self.dependencies.authentication.authenticate(
                    BearerCredential(header[7:])
                )
            except Exception:
                status, body = 401, {"error": "authentication_failed"}
            else:
                started = tracer.now() if tracer is not None else None
                data = bytearray()
                while True:
                    event = await receive()
                    if event["type"] == "http.disconnect":
                        return
                    data.extend(event.get("body", b""))
                    if len(data) > 1_048_576:
                        break
                    if not event.get("more_body", False):
                        break
                try:
                    if len(data) > 1_048_576:
                        raise ValueError("payload too large")
                    payload = json.loads(bytes(data))
                    if isinstance(payload, dict):
                        named = payload.get("operation", "invoke")
                        operation = named if named in _OPERATION_NAMES else "unknown"
                        inner = payload.get("request")
                        claimed = (inner if isinstance(inner, dict) else payload).get(
                            "initiative_id"
                        )
                        initiative = claimed if isinstance(claimed, str) else None
                    if isinstance(payload, dict) and payload.get("operation") in OPERATIONS:
                        request = payload
                    elif isinstance(payload, dict) and payload.get("operation") == "plan":
                        request = PlanInvocation.model_validate(payload)
                    elif isinstance(payload, dict) and payload.get("operation") == "execute_plan":
                        request = ExecuteInvocation.model_validate(payload)
                    elif (
                        isinstance(payload, dict) and payload.get("operation") == "start_execution"
                    ):
                        request = StartInvocation.model_validate(payload)
                    elif isinstance(payload, dict) and payload.get("operation") in {
                        "execution_status",
                        "resume_execution",
                        "cancel_execution",
                    }:
                        request = ControlInvocation.model_validate(payload)
                    else:
                        request = SingleAgentRequest.model_validate(payload)
                except (ValidationError, ValueError):
                    status, body = 400, {"error": "invalid_request"}
                else:
                    if isinstance(request, dict):
                        status, body = await dispatch(self.dependencies, request, principal)
                    elif isinstance(
                        request, (ExecuteInvocation, StartInvocation, ControlInvocation)
                    ):
                        recovery = self.dependencies.recovery
                        if recovery is None:
                            status, body = 503, {"error": "recovery_not_configured"}
                        else:
                            try:
                                if isinstance(request, ExecuteInvocation):
                                    admitted = recovery.start(
                                        StartExecution(
                                            plan_id=request.request.plan_id,
                                            initiative_id=request.request.initiative_id,
                                            idempotency_key=f"legacy.{request.request.plan_id}",
                                        ),
                                        principal,
                                    )
                                    result = await recovery.resume(
                                        ExecutionRequest(
                                            execution_id=admitted.execution_id,
                                            initiative_id=admitted.initiative_id,
                                        ),
                                        principal,
                                    )
                                elif isinstance(request, StartInvocation):
                                    result = recovery.start(request.request, principal)
                                elif request.operation == "execution_status":
                                    result = recovery.status(request.request, principal)
                                elif request.operation == "cancel_execution":
                                    result = await recovery.cancel(request.request, principal)
                                else:
                                    result = await recovery.resume(request.request, principal)
                                status, body = 200, public_execution(result)
                            except PlanError as error:
                                status = 403 if error.code == "authorization_failed" else 409
                                if (
                                    error.code.endswith("storage_failed")
                                    or error.code == "plan_persistence_failed"
                                ):
                                    status = 503
                                if error.code.endswith("not_found"):
                                    status = 404
                                body = {"error": error.code}
                            except ValueError:
                                status, body = 400, {"error": "invalid_execution"}
                    elif isinstance(request, PlanInvocation):
                        if self.dependencies.planning is None:
                            status, body = 503, {"error": "planning_not_configured"}
                        else:
                            try:
                                result = self.dependencies.planning.accept(
                                    request.request, principal
                                )
                                status, body = 200, result.model_dump(mode="json")
                            except PlanError as error:
                                status = 403 if error.code == "authorization_failed" else 409
                                if error.code == "plan_persistence_failed":
                                    status = 503
                                body = {"error": error.code}
                            except ValueError:
                                status, body = 400, {"error": "invalid_plan"}
                    else:
                        result = await self.dependencies.orchestrator.execute(request, principal)
                        status, body = 200, result.model_dump(mode="json")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    *self._trace(started, operation, initiative, status, body),
                ],
            }
        )
        await send({"type": "http.response.body", "body": json.dumps(body).encode()})


def create_app():
    """Deployment-owned Python factory supplies repositories, policy and credential adapters."""
    module, name = os.environ["AIDLC_ORCHESTRATOR_FACTORY"].split(":", 1)
    dependencies = getattr(importlib.import_module(module), name)()
    if not isinstance(dependencies, Dependencies):
        raise TypeError("factory must return Dependencies")
    return RuntimeApp(dependencies)

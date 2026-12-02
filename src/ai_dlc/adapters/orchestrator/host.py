"""AgentCore HTTP contract host with an explicitly composed application service."""

import importlib
import json
import os
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from ai_dlc.application.agent_harness.models import ContractModel
from ai_dlc.application.authentication import AuthenticationService, BearerCredential
from ai_dlc.application.orchestrator.service import Orchestrator, SingleAgentRequest
from ai_dlc.application.planning import PlanError, PlanningRequest, PlanningService
from ai_dlc.application.workflow.executor import ExecutePlanRequest, WorkflowExecutor
from ai_dlc.application.workflow.recovery import RecoveryService
from ai_dlc.application.workflow.recovery_models import ExecutionRequest, StartExecution

from .operations import OPERATIONS, dispatch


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


class RuntimeApp:
    def __init__(self, dependencies: Dependencies):
        self.dependencies = dependencies

    async def __call__(self, scope, receive, send):
        status, body = 404, {"error": "not_found"}
        if scope["type"] != "http":
            return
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
                                status, body = (
                                    200,
                                    result.model_dump(
                                        mode="json",
                                        exclude={
                                            "claim_token": True,
                                            "steps": {
                                                "__all__": {
                                                    "attempts": {"__all__": {"endpoint": True}}
                                                }
                                            },
                                        },
                                    ),
                                )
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
                "headers": [(b"content-type", b"application/json")],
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

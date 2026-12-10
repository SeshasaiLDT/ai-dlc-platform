"""Amazon Bedrock Converse behind the harness ``ModelProvider`` port (AIDLC-88).

``GovernedModelClient`` chooses the deployment and puts its ID in the invocation metadata; this
adapter only looks that deployment up in the model registry and calls it. The client is injected
(``boto3.client("bedrock-runtime")``); this module imports no SDK.

Nothing from the prompt or the reply is logged or put in an error. Failures become the harness
error codes the governance layer already classifies. A timeout is reported as a timeout so the
governance layer keeps the budget hold: the call may have run.
"""

from __future__ import annotations

import asyncio

from ai_dlc.application.agent_harness import (
    AgentContext,
    ExecutionError,
    ExecutionResult,
    ExecutionStatus,
    Invocation,
)

_CODES = {
    "ThrottlingException": ("rate_limited", True),
    "TooManyRequestsException": ("rate_limited", True),
    "ServiceQuotaExceededException": ("rate_limited", True),
    "ModelNotReadyException": ("model_overloaded", True),
    "ServiceUnavailableException": ("provider_unavailable", True),
    "InternalServerException": ("provider_unavailable", True),
    "ModelErrorException": ("provider_unavailable", True),
    "ModelTimeoutException": ("deadline_exceeded", False),
    "AccessDeniedException": ("authorization_failed", False),
    "UnrecognizedClientException": ("authentication_failed", False),
    "ExpiredTokenException": ("authentication_failed", False),
    "ResourceNotFoundException": ("model_not_found", False),
}
_TIMEOUT_TYPES = {"ReadTimeoutError", "ConnectTimeoutError", "TimeoutError"}


class BedrockConverseProvider:
    def __init__(self, client, registry, *, max_output_tokens: int = 4096) -> None:
        self._client, self._registry, self._max_output = client, registry, max_output_tokens

    async def invoke_model(
        self, role: str, request: Invocation, *, context: AgentContext
    ) -> ExecutionResult:
        del role  # the governance layer already resolved the role to a deployment
        deployment_id = (request.metadata or {}).get("deployment_id")
        prompt = request.input.get("prompt")
        if not isinstance(deployment_id, str) or not isinstance(prompt, str) or not prompt:
            return self._failed(context, "invalid_request")
        try:
            registered = self._registry.get(deployment_id)
        except Exception:  # noqa: BLE001 - an unknown deployment is never guessed at
            return self._failed(context, "model_not_found")
        spec = registered.spec
        model_id = spec.inference_profile_id or spec.model_identifier
        limit = min(self._max_output, spec.context.max_output_tokens)
        try:
            response = await asyncio.to_thread(
                self._client.converse,
                modelId=model_id,
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"maxTokens": limit, "temperature": 0},
            )
        except Exception as error:  # noqa: BLE001 - mapped to a stable code below
            return self._failed(context, *self._classify(error))
        try:
            parts = response["output"]["message"]["content"]
            text = "".join(part["text"] for part in parts if isinstance(part.get("text"), str))
            usage = response["usage"]
            reported = {
                "input_tokens": int(usage["inputTokens"]),
                "output_tokens": int(usage["outputTokens"]),
            }
        except (KeyError, TypeError, ValueError):
            return self._failed(context, "provider_unavailable", True)
        if response.get("stopReason") in {"guardrail_intervened", "content_filtered"}:
            return self._failed(context, "content_policy_violation", metadata={"usage": reported})
        if response.get("stopReason") == "model_context_window_exceeded":
            return self._failed(context, "context_length_exceeded", metadata={"usage": reported})
        if response.get("stopReason") == "max_tokens":
            # Cut off at the output limit: not a complete answer, so not a success.
            return self._failed(context, "output_truncated", metadata={"usage": reported})
        if not text:
            return self._failed(context, "provider_unavailable", True, {"usage": reported})
        return ExecutionResult(
            status=ExecutionStatus.SUCCEEDED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            output={"text": text},
            metadata={"usage": reported},
        )

    @staticmethod
    def _classify(error: Exception) -> tuple[str, bool]:
        if type(error).__name__ in _TIMEOUT_TYPES or isinstance(error, TimeoutError):
            return "deadline_exceeded", False
        response = getattr(error, "response", None)
        code = response.get("Error", {}).get("Code") if isinstance(response, dict) else None
        if code == "ValidationException":
            message = str(response.get("Error", {}).get("Message", "")).lower()
            too_long = "too long" in message or "context" in message or "max tokens" in message
            return ("context_length_exceeded" if too_long else "invalid_request"), False
        return _CODES.get(code, ("provider_unavailable", True))

    @staticmethod
    def _failed(context, code, retryable=False, metadata=None) -> ExecutionResult:
        return ExecutionResult(
            status=ExecutionStatus.FAILED,
            request_id=context.request_id,
            correlation_id=context.correlation_id,
            trace_id=context.trace_id,
            error=ExecutionError(code=code, message="Model call failed", retryable=retryable),
            metadata=metadata,
        )

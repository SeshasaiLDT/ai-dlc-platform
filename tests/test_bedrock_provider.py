"""The Bedrock Converse adapter (AIDLC-88) against a client double: mapping only, no AWS."""

import asyncio

import pytest
from support.capability_runtime import Runtime
from support.deployment import ClientError
from test_model_registry import Env, spec

from ai_dlc.adapters.model_governance.bedrock import BedrockConverseProvider
from ai_dlc.application.agent_harness import ExecutionStatus, Invocation
from ai_dlc.application.model_governance.fallback import ModelFailure, classify_model_failure

SECRET_PROMPT = "canary-prompt-content"


class Client:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.reply or {
            "output": {"message": {"content": [{"text": "hello"}, {"text": " world"}]}},
            "usage": {"inputTokens": 11, "outputTokens": 7},
            "stopReason": "end_turn",
        }


def invoke(client, *, deployment="dep-a", prompt=SECRET_PROMPT, registry=None):
    env = registry or Env()
    if registry is None:
        env.add("dep-a", inference_profile_id="us.model-x.v1")
        env.add("dep-b", context=spec().context.model_copy(update={"max_output_tokens": 512}))
    provider = BedrockConverseProvider(client, env.reader)
    request = Invocation(input={"prompt": prompt}, metadata={"deployment_id": deployment})
    return asyncio.run(
        provider.invoke_model("standard_reasoning", request, context=Runtime().context())
    )


def test_the_selected_deployment_is_called_and_usage_is_reported_for_accounting():
    client = Client()
    result = invoke(client)
    assert result.status is ExecutionStatus.SUCCEEDED and result.output == {"text": "hello world"}
    assert result.metadata == {"usage": {"input_tokens": 11, "output_tokens": 7}}
    (call,) = client.calls
    assert call["modelId"] == "us.model-x.v1"  # the inference profile wins over the model ID
    assert call["inferenceConfig"] == {"maxTokens": 4096, "temperature": 0}


def test_the_output_limit_never_exceeds_the_registered_deployment():
    client = Client()
    invoke(client, deployment="dep-b")
    assert client.calls[0]["modelId"] == "model-x.v1"
    assert client.calls[0]["inferenceConfig"]["maxTokens"] == 512


def test_an_unknown_deployment_or_empty_prompt_never_reaches_the_provider():
    client = Client()
    assert invoke(client, deployment="not-registered").error.code == "model_not_found"
    assert invoke(client, prompt="").error.code == "invalid_request"
    assert client.calls == []


@pytest.mark.parametrize(
    ("code", "failure"),
    [
        ("ThrottlingException", ModelFailure.THROTTLED),
        ("ServiceUnavailableException", ModelFailure.PROVIDER_UNAVAILABLE),
        ("ModelNotReadyException", ModelFailure.PROVIDER_UNAVAILABLE),
        ("InternalServerException", ModelFailure.PROVIDER_UNAVAILABLE),
        ("ModelTimeoutException", ModelFailure.TIMEOUT),
        ("UnrecognizedClientException", ModelFailure.AUTHENTICATION),
        ("SomethingNew", ModelFailure.PROVIDER_UNAVAILABLE),
    ],
)
def test_provider_errors_map_to_the_failure_classes_governance_acts_on(code, failure):
    result = invoke(Client(error=ClientError(code)))
    assert result.status is ExecutionStatus.FAILED
    assert classify_model_failure(result) is failure
    assert "details withheld" not in result.model_dump_json()
    assert SECRET_PROMPT not in result.model_dump_json()


def test_a_client_side_timeout_is_an_uncertain_outcome_not_a_retryable_error():
    class ReadTimeoutError(Exception):
        pass

    for error in (ReadTimeoutError("endpoint https://bedrock-runtime..."), TimeoutError()):
        result = invoke(Client(error=error))
        assert classify_model_failure(result) is ModelFailure.TIMEOUT
        assert result.error.retryable is False


def test_content_filtering_and_context_overflow_are_distinguished_and_still_accounted():
    reply = {
        "output": {"message": {"content": [{"text": "partial"}]}},
        "usage": {"inputTokens": 5, "outputTokens": 1},
    }
    filtered = invoke(Client(reply={**reply, "stopReason": "guardrail_intervened"}))
    assert classify_model_failure(filtered) is ModelFailure.POLICY_VIOLATION
    assert filtered.metadata == {"usage": {"input_tokens": 5, "output_tokens": 1}}
    overflow = invoke(Client(reply={**reply, "stopReason": "model_context_window_exceeded"}))
    assert classify_model_failure(overflow) is ModelFailure.CONTEXT_CAPACITY
    # Cut off at the output limit: partial text is not a completed answer.
    truncated = invoke(Client(reply={**reply, "stopReason": "max_tokens"}))
    assert truncated.status is ExecutionStatus.FAILED
    assert truncated.error.code == "output_truncated" and not truncated.error.retryable


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"output": {"message": {"content": []}}, "usage": {"inputTokens": 1, "outputTokens": 0}},
        {"output": {"message": {"content": [{"text": "x"}]}}},
        {
            "output": {"message": {"content": [{"toolUse": {}}]}},
            "usage": {"inputTokens": 1, "outputTokens": 1},
        },
    ],
)
def test_a_response_without_text_or_usage_is_a_failure_not_an_empty_success(reply):
    result = invoke(Client(reply=reply or {"unexpected": True}))
    assert result.status is ExecutionStatus.FAILED

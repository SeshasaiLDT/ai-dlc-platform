"""What Amazon Bedrock offers in one region, for the Model Configuration screen.

The client is injected (``boto3.client("bedrock")``, the control-plane API, not
``bedrock-runtime``). Two read-only calls: ``ListFoundationModels`` and
``ListInferenceProfiles``. Nothing here invokes a model, and a listed model is not thereby
registered or enabled: an administrator still registers a deployment and its governance.
IAM: ``bedrock:ListFoundationModels`` and ``bedrock:ListInferenceProfiles`` on ``*``.
"""

from ai_dlc.application.console.models import AvailableModel

_MAX_PAGES = 20


class BedrockModelInventory:
    def __init__(self, client, *, region: str) -> None:
        self._client, self._region = client, region

    def list_available(self) -> tuple[AvailableModel, ...]:
        found = []
        for summary in self._client.list_foundation_models().get("modelSummaries", ()):
            identifier = summary.get("modelId")
            if not isinstance(identifier, str) or not identifier:
                continue
            found.append(
                AvailableModel(
                    model_identifier=identifier[:128],
                    name=str(summary.get("modelName") or identifier)[:200],
                    provider=str(summary.get("providerName") or "unknown")[:80],
                    kind="foundation_model",
                    region=self._region,
                    input_modalities=tuple(
                        str(item) for item in summary.get("inputModalities", ())[:8]
                    ),
                    active=(summary.get("modelLifecycle") or {}).get("status") == "ACTIVE",
                )
            )
        token = None
        for _ in range(_MAX_PAGES):
            arguments = {"maxResults": 100, **({"nextToken": token} if token else {})}
            page = self._client.list_inference_profiles(**arguments)
            for summary in page.get("inferenceProfileSummaries", ()):
                identifier = summary.get("inferenceProfileId")
                if not isinstance(identifier, str) or not identifier:
                    continue
                found.append(
                    AvailableModel(
                        model_identifier=identifier[:128],
                        name=str(summary.get("inferenceProfileName") or identifier)[:200],
                        # "us.anthropic.claude-..." -> "anthropic"
                        provider=(identifier.split(".")[1] if identifier.count(".") >= 2 else "")[
                            :80
                        ]
                        or "unknown",
                        kind="inference_profile",
                        region=self._region,
                        active=summary.get("status") == "ACTIVE",
                    )
                )
            token = page.get("nextToken")
            if not token:
                break
        return tuple(found)

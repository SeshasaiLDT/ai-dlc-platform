"""Cohere Embed v4 on Amazon Bedrock, document side (``input_type: search_document``).

The ``bedrock-runtime`` client is injected; this module imports no SDK. The client should be
built without SDK retries and with a short read timeout: retries are counted here, with
backoff, and stop at the caller's deadline so an invocation is never spent waiting.

Queries must be embedded with the same model and dimension and ``input_type: search_query``
under the same embedding profile. That is the retrieval side's job, not this class's.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from time import monotonic, sleep

from ai_dlc.application.knowledge.ingestion import IngestionFailed, validate_vectors

MODEL_ID = "cohere.embed-v4:0"
DIMENSIONS = 1024
PROFILE = "cohere-embed-v4-1024"
#: The service limit on ``texts`` in one request.
MAX_TEXTS = 96

_TRANSIENT_CODES = frozenset(
    {
        "ThrottlingException",
        "TooManyRequestsException",
        "ModelTimeoutException",
        "ModelNotReadyException",
        "ServiceUnavailableException",
        "InternalServerException",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)
_TRANSIENT_TYPES = frozenset(
    {
        "ReadTimeoutError",
        "ConnectTimeoutError",
        "EndpointConnectionError",
        "ConnectionClosedError",
        "ConnectionError",
        "TimeoutError",
    }
)


def _transient(error: Exception) -> bool:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return response.get("Error", {}).get("Code") in _TRANSIENT_CODES
    return type(error).__name__ in _TRANSIENT_TYPES


def parse_embeddings(payload: object) -> object:
    """The float vectors of a response, in either documented shape.

    ``embeddings_by_type``: ``{"embeddings": {"float": [[...]]}}``.
    ``embeddings_floats``: ``{"embeddings": [[...]]}``.
    """
    if not isinstance(payload, dict):
        raise IngestionFailed("embedding_response_invalid")
    embeddings = payload.get("embeddings")
    if isinstance(embeddings, dict):
        embeddings = embeddings.get("float")
    if not isinstance(embeddings, list):
        raise IngestionFailed("embedding_response_invalid")
    return embeddings


class CohereDocumentEmbedder:
    dimensions = DIMENSIONS

    def __init__(
        self,
        client,
        *,
        model_id: str = MODEL_ID,
        profile: str = PROFILE,
        max_attempts: int = 4,
        backoff_seconds: float = 0.5,
        clock: Callable[[], float] = monotonic,
        pause: Callable[[float], None] = sleep,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("at least one attempt is required")
        self._client, self._model, self.profile = client, model_id, profile
        self._attempts, self._backoff = max_attempts, backoff_seconds
        self._clock, self._pause = clock, pause

    def embed_documents(
        self, texts: list[str], *, deadline: float | None = None
    ) -> list[list[float]]:
        if not texts or len(texts) > MAX_TEXTS:
            raise ValueError("between 1 and 96 texts per request")
        body = json.dumps(
            {
                "texts": texts,
                "input_type": "search_document",
                "embedding_types": ["float"],
                "output_dimension": DIMENSIONS,
            }
        )
        payload = self._invoke(body, deadline)
        return validate_vectors(parse_embeddings(payload), count=len(texts), dimensions=DIMENSIONS)

    def _invoke(self, body: str, deadline: float | None) -> object:
        for attempt in range(1, self._attempts + 1):
            if deadline is not None and self._clock() >= deadline:
                raise IngestionFailed("deadline_exceeded")
            try:
                response = self._client.invoke_model(
                    modelId=self._model,
                    contentType="application/json",
                    accept="application/json",
                    body=body,
                )
                return json.loads(response["body"].read())
            except ValueError:
                raise IngestionFailed("embedding_response_invalid") from None
            except Exception as error:  # noqa: BLE001 - SDK errors can quote the request body
                if not _transient(error):
                    raise IngestionFailed("embedding_failed") from None
                if attempt == self._attempts:
                    raise IngestionFailed("embedding_unavailable") from None
            delay = self._backoff * 2 ** (attempt - 1)
            if deadline is not None and self._clock() + delay >= deadline:
                raise IngestionFailed("deadline_exceeded")
            self._pause(delay)
        raise IngestionFailed("embedding_unavailable")  # pragma: no cover - loop always returns

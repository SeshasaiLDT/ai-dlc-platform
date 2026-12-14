"""Cohere Embed v4 query embeddings through Amazon Bedrock Runtime.

The query side of the ``cohere-embed-v4-1024`` embedding space. Stored chunks are embedded with
``input_type: search_document``; a question must be embedded with ``input_type: search_query``
in the same model and dimension, or cosine distances between the two mean nothing.

The request and both documented response shapes follow the Bedrock model reference for
``cohere.embed-v4:0``. The response is validated in full before a vector is returned: exactly
one vector, of the configured size, of finite numbers. Nothing from the question or the response
appears in an error.
"""

from __future__ import annotations

import json
import math

#: Output sizes Embed v4 offers.
DIMENSIONS = (256, 512, 1024, 1536)
#: Model and inference-profile identifiers this adapter speaks for.
FAMILY = "cohere.embed-"


def is_cohere_embedding_model(model_id: str) -> bool:
    """True for ``cohere.embed-v4:0`` and for an inference profile or ARN that names it."""
    return FAMILY in model_id


def parse_embeddings(payload: object) -> list[list[float]]:
    """``{"embeddings": {"float": [[...]]}}`` or ``{"embeddings": [[...]]}``; nothing else."""
    embeddings = payload.get("embeddings") if isinstance(payload, dict) else None
    if isinstance(embeddings, dict):
        embeddings = embeddings.get("float")
    if not isinstance(embeddings, list):
        raise ValueError("unexpected embedding response")
    return embeddings


class CohereQueryEmbedder:
    """One question in, one ``search_query`` vector out."""

    input_type = "search_query"

    def __init__(self, client, *, model_id: str, dimensions: int, profile: str) -> None:
        if dimensions not in DIMENSIONS:
            raise ValueError("unsupported embedding size for Cohere Embed v4")
        self._client, self._model, self._dimensions = client, model_id, dimensions
        self.profile, self.model_id = profile, model_id

    def embed(self, text: str) -> list[float]:
        response = self._client.invoke_model(
            modelId=self._model,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(
                {
                    "texts": [text],
                    "input_type": self.input_type,
                    "embedding_types": ["float"],
                    "output_dimension": self._dimensions,
                }
            ),
        )
        try:
            vectors = parse_embeddings(json.loads(response["body"].read()))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("unexpected embedding response") from None
        if len(vectors) != 1 or not isinstance(vectors[0], list):
            raise ValueError("unexpected embedding response")
        vector = vectors[0]
        if len(vector) != self._dimensions or not all(
            isinstance(item, int | float) and not isinstance(item, bool) and math.isfinite(item)
            for item in vector
        ):
            raise ValueError("unexpected embedding size")
        return [float(item) for item in vector]

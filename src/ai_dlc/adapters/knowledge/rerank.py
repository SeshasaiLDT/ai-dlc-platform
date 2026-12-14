"""Cohere Rerank 3.5 through the Amazon Bedrock ``Rerank`` API (``bedrock-agent-runtime``).

One call per retrieval: one text query, the shortlisted chunk texts as inline documents, and
every document asked back so the answer is a complete ranking. Request and response follow the
``Rerank`` operation of the ``bedrock-agent-runtime`` service model.

The answer is trusted for order only. ``parse_results`` accepts it only when every entry has an
in-range integer ``index`` and a finite numeric ``relevanceScore``; whether it ranks every
document exactly once is checked again by the retrieval pipeline, which then maps each index
back to the candidate it sent. Returned document text is ignored.

Nothing from the query, the documents or a service error message appears in an exception.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from re import fullmatch

from ai_dlc.application.knowledge.hybrid import (
    RERANK_INVALID,
    RERANK_TIMEOUT,
    RERANK_UNAVAILABLE,
    RerankFailure,
)

#: Limits of the ``Rerank`` operation.
MAX_SOURCES, MAX_TEXT = 1000, 32_000
MODEL_ARN = (
    r"arn:aws[a-z-]*:bedrock:[a-z0-9-]+:(\d{12})?:"
    r"(foundation-model|inference-profile|application-inference-profile)/[A-Za-z0-9.:_-]{1,128}"
)
_TIMEOUTS = {"ReadTimeoutError", "ConnectTimeoutError", "EndpointConnectionError"}


def parse_results(response: object, size: int) -> list[tuple[int, float]]:
    results = response.get("results") if isinstance(response, dict) else None
    if not isinstance(results, list) or (isinstance(response, dict) and response.get("nextToken")):
        # Every document was requested in one page; a continuation means the answer is partial.
        raise RerankFailure(RERANK_INVALID)
    ranking = []
    for item in results:
        index = item.get("index") if isinstance(item, dict) else None
        score = item.get("relevanceScore") if isinstance(item, dict) else None
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < size:
            raise RerankFailure(RERANK_INVALID)
        if isinstance(score, bool) or not isinstance(score, int | float):
            raise RerankFailure(RERANK_INVALID)
        if not math.isfinite(score):
            raise RerankFailure(RERANK_INVALID)
        ranking.append((index, float(score)))
    return ranking


class BedrockReranker:
    def __init__(self, client, *, model_arn: str) -> None:
        if fullmatch(MODEL_ARN, model_arn) is None:
            raise ValueError("invalid rerank model ARN")
        self._client, self._arn = client, model_arn
        #: The model identifier without account or region, for telemetry.
        self.model = model_arn.rsplit("/", 1)[-1]

    def rerank(self, query: str, documents: Sequence[str]) -> list[tuple[int, float]]:
        if not 1 <= len(documents) <= MAX_SOURCES or not query:
            raise RerankFailure(RERANK_INVALID)
        request = {
            "queries": [{"type": "TEXT", "textQuery": {"text": query[:MAX_TEXT]}}],
            "sources": [
                {
                    "type": "INLINE",
                    "inlineDocumentSource": {
                        "type": "TEXT",
                        "textDocument": {"text": document[:MAX_TEXT]},
                    },
                }
                for document in documents
            ],
            "rerankingConfiguration": {
                "type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {
                    "numberOfResults": len(documents),
                    "modelConfiguration": {"modelArn": self._arn},
                },
            },
        }
        try:
            response = self._client.rerank(**request)
        except Exception as error:  # noqa: BLE001 - the SDK's message can quote the request
            timed_out = type(error).__name__ in _TIMEOUTS
            raise RerankFailure(RERANK_TIMEOUT if timed_out else RERANK_UNAVAILABLE) from None
        return parse_results(response, len(documents))

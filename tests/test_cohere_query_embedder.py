"""The query side of the ``cohere-embed-v4-1024`` embedding space.

Stored chunks are embedded with ``search_document``; these checks pin the ``search_query``
request, both response shapes Bedrock documents for Cohere Embed v4, full validation of the
response, and that every other model keeps the Titan request it had.
"""

import io
import json

import pytest

from ai_dlc.adapters.knowledge.cohere_query import CohereQueryEmbedder, parse_embeddings
from ai_dlc.adapters.knowledge.pgvector import BedrockEmbedder, query_embedder

MODEL, PROFILE = "cohere.embed-v4:0", "cohere-embed-v4-1024"
QUESTION = "how long is a seat held?"


class Runtime:
    """A ``bedrock-runtime`` client double that records requests and replies with a fixture."""

    def __init__(self, reply):
        self.reply, self.calls = reply, []

    def invoke_model(self, **request):
        self.calls.append(request)
        body = self.reply if isinstance(self.reply, bytes) else json.dumps(self.reply).encode()
        return {"body": io.BytesIO(body)}


def embedder(reply, **changes):
    values = {"model_id": MODEL, "dimensions": 1024, "profile": PROFILE} | changes
    runtime = Runtime(reply)
    return CohereQueryEmbedder(runtime, **values), runtime


VECTOR = [0.001 * index for index in range(1024)]
# The two shapes in the Bedrock model reference: `embeddings_by_type` and `embeddings_floats`.
BY_TYPE = {"id": "r1", "embeddings": {"float": [VECTOR]}, "response_type": "embeddings_by_type"}
FLOATS = {"id": "r1", "embeddings": [VECTOR], "response_type": "embeddings_floats"}


def test_a_question_is_sent_as_one_search_query_text_in_float_at_1024_dimensions():
    subject, runtime = embedder(BY_TYPE)
    assert subject.embed(QUESTION) == VECTOR
    (call,) = runtime.calls
    assert call["modelId"] == MODEL
    assert call["contentType"] == call["accept"] == "application/json"
    assert json.loads(call["body"]) == {
        "texts": [QUESTION],
        "input_type": "search_query",
        "embedding_types": ["float"],
        "output_dimension": 1024,
    }
    # The profile is the ingestion side's: rows written under another one are never compared.
    assert subject.profile == PROFILE and subject.model_id == MODEL


@pytest.mark.parametrize("reply", [BY_TYPE, FLOATS], ids=["by_type", "floats"])
def test_both_documented_response_shapes_are_read(reply):
    subject, _ = embedder(reply)
    vector = subject.embed(QUESTION)
    assert vector == VECTOR and all(isinstance(item, float) for item in vector)


@pytest.mark.parametrize(
    "reply",
    [
        b"not json",
        {},
        {"embeddings": None},
        {"embeddings": {"int8": [[1] * 1024]}},
        {"embeddings": {"float": []}},
        {"embeddings": {"float": [VECTOR, VECTOR]}},  # one question, one vector
        {"embeddings": {"float": [VECTOR[:512]]}},
        {"embeddings": [[*VECTOR[:-1], "0.5"]]},
        {"embeddings": [[*VECTOR[:-1], True]]},
        {"embeddings": [[*VECTOR[:-1], None]]},
        {"embeddings": [{"float": VECTOR}]},
    ],
)
def test_a_response_that_is_not_exactly_one_finite_vector_of_the_right_size_is_refused(reply):
    subject, _ = embedder(reply)
    with pytest.raises(ValueError) as refused:
        subject.embed(QUESTION)
    assert QUESTION not in str(refused.value) and "0.001" not in str(refused.value)


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_refused(bad):
    body = json.dumps({"embeddings": [VECTOR]}).replace("0.001,", f"{bad},", 1).encode()
    subject, _ = embedder(body)
    with pytest.raises(ValueError):
        subject.embed(QUESTION)


def test_only_sizes_the_model_offers_can_be_configured():
    for size in (256, 512, 1024, 1536):
        CohereQueryEmbedder(Runtime(BY_TYPE), model_id=MODEL, dimensions=size, profile="p")
    with pytest.raises(ValueError):
        CohereQueryEmbedder(Runtime(BY_TYPE), model_id=MODEL, dimensions=768, profile="p")
    assert parse_embeddings({"embeddings": {"float": [[1.0]]}}) == [[1.0]]


@pytest.mark.parametrize(
    "model_id",
    [
        MODEL,
        "us.cohere.embed-v4:0",
        "arn:aws:bedrock:us-east-1:111122223333:inference-profile/us.cohere.embed-v4:0",
    ],
)
def test_cohere_embed_models_get_the_cohere_request(model_id):
    chosen = query_embedder(Runtime(BY_TYPE), model_id=model_id, dimensions=1024, profile=PROFILE)
    assert isinstance(chosen, CohereQueryEmbedder)
    chosen.embed(QUESTION)


@pytest.mark.parametrize("model_id", ["amazon.titan-embed-text-v2:0", "embed-model.v2"])
def test_every_other_model_keeps_the_titan_request(model_id):
    runtime = Runtime({"embedding": [0.5] * 1024})
    chosen = query_embedder(runtime, model_id=model_id, dimensions=1024, profile="titan-v2-1024")
    assert type(chosen) is BedrockEmbedder
    assert chosen.embed(QUESTION) == [0.5] * 1024
    assert json.loads(runtime.calls[0]["body"]) == {
        "inputText": QUESTION,
        "dimensions": 1024,
        "normalize": True,
    }
    assert chosen.profile == "titan-v2-1024"

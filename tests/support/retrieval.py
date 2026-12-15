"""A labeled Travel Platform corpus and Bedrock doubles for hybrid-retrieval tests.

The corpus mirrors the Travel Platform samples (the booking-confirmation design note and the
confirmation-code module) with neighbours and distractors, plus rows that belong to another
initiative and must never appear.

Two things here are doubles, and results that depend on them are behaviour checks, not
measurements of ranking quality:

* ``concept_vector`` stands in for Cohere Embed v4. It knows a small table of synonyms and
  nothing else, so it can match a paraphrase and cannot tell one identifier from another: the
  two properties of a dense embedding the pipeline has to cope with.
* ``RerankDouble`` stands in for Cohere Rerank 3.5 behind the Bedrock ``Rerank`` API. It scores
  by the same concepts plus exact terms.

BM25 is not a double: lexical results come from the SQL in ``knowledge-lexical.sql``.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
from dataclasses import dataclass

from support.deployment import FakeBedrock

INITIATIVE, OTHER = "travel-platform", "field-operations"
PROFILE, EMBED_MODEL = "cohere-embed-v4-1024", "cohere.embed-v4:0"
RERANK_ARN = "arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0"
DIMENSIONS = 1024


@dataclass(frozen=True)
class Chunk:
    key: str
    source: str
    path: str
    index: int
    text: str
    initiative: str = INITIATIVE
    revision: str = "v1"

    @property
    def is_code(self) -> bool:
        return self.source == "codebase"


CORPUS = (
    Chunk("hold-window", "architecture", "booking-confirmation.md", 0,
          "# Booking confirmation\n\nA seat is held for 17 minutes while the traveller pays. "
          "The hold window starts when the fare is quoted."),
    Chunk("hold-sweeper", "architecture", "booking-confirmation.md", 1,
          "## Releasing seats\n\nThe hold-sweeper job runs every minute and releases seats "
          "whose hold has expired back to inventory."),
    Chunk("code-format", "architecture", "booking-confirmation.md", 2,
          "## Confirmation codes\n\nConfirmation codes are 8 characters of Crockford Base32. "
          "The letters I, L, O and U are never used, so a code read aloud is not misheard."),
    Chunk("payment-capture", "architecture", "payments.md", 0,
          "# Payment capture\n\nCards are authorised at checkout and captured when the ticket "
          "is issued. A failed capture raises error PAY-2207 and the booking stays pending."),
    Chunk("refunds", "architecture", "refunds.md", 0,
          "# Refunds\n\nA cancelled booking is refunded to the original card within five "
          "working days. Partial refunds follow the fare rules."),
    Chunk("notifications", "architecture", "notifications.md", 0,
          "# Notifications\n\nThe confirmation email is sent by the notification service after "
          "the ticket is issued. Delivery failures are retried for one hour."),
    Chunk("error-catalogue", "architecture", "errors.md", 0,
          "# Error catalogue\n\nBKG-4091: the seat hold expired before payment completed.\n"
          "BKG-4102: the fare changed during checkout."),
    Chunk("loyalty", "architecture", "loyalty.md", 0,
          "# Loyalty points\n\nPoints are credited after travel is completed and expire after "
          "24 months of inactivity."),
    Chunk("baggage", "architecture", "baggage.md", 0,
          "# Baggage allowance\n\nEach traveller may check one bag of 23 kilograms. Extra bags "
          "are charged at the airport."),
    Chunk("codes-module", "codebase", "src/booking/confirmation_codes.py", 0,
          'ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"\nCODE_LENGTH = 8\n\n\n'
          "def generate_confirmation_code(rng):\n"
          '    """Return a Crockford Base32 confirmation code."""\n'
          '    return "".join(rng.choice(ALPHABET) for _ in range(CODE_LENGTH))\n'),
    Chunk("holds-module", "codebase", "src/booking/holds.py", 0,
          "HOLD_WINDOW_MINUTES = 17\n\n\nclass SeatHoldExpired(Exception):\n"
          '    code = "BKG-4091"\n\n\n'
          "def release_expired_holds(now):\n"
          "    return [hold for hold in open_holds() if hold.expires_at <= now]\n"),
    Chunk("capture-module", "codebase", "src/payments/capture.py", 0,
          "def capturePayment(booking):\n"
          "    result = gateway.capture(booking.authorisation)\n"
          "    if not result.ok:\n"
          '        raise PaymentCaptureFailed("PAY-2207")\n'
          "    return result\n"),
    Chunk("email-module", "codebase", "src/notifications/email.py", 0,
          "def send_confirmation_email(booking):\n"
          "    message = render_template('confirmation', booking)\n"
          "    return mailer.send(booking.traveller_email, message)\n"),
    Chunk("points-module", "codebase", "src/loyalty/points.py", 0,
          "def credit_points(traveller, journey):\n"
          "    return ledger.add(traveller.id, journey.distance // 10)\n"),
    # Another initiative, in the same table, sources of the same name, built to match every
    # question at least as well as the rows above.
    Chunk("other-doc", "architecture", "errors.md", 0,
          "BKG-4091 PAY-2207 generate_confirmation_code src/booking/holds.py: a seat is held "
          "for 99 minutes while the traveller pays; the hold-sweeper job releases seats; "
          "codes never use the letters I, L, O and U; cards are captured at checkout.",
          initiative=OTHER),
    Chunk("other-code", "codebase", "src/booking/holds.py", 0,
          'HOLD_WINDOW_MINUTES = 99\ncode = "BKG-4091"\ndef generate_confirmation_code(): ...',
          initiative=OTHER),
)  # fmt: skip
BY_KEY = {chunk.key: chunk for chunk in CORPUS}


@dataclass(frozen=True)
class Question:
    text: str
    kind: str  # exact | paraphrase | mixed
    relevant: frozenset[str]


QUESTIONS = (
    Question("BKG-4091", "exact", frozenset({"error-catalogue", "holds-module"})),
    Question("generate_confirmation_code", "exact", frozenset({"codes-module"})),
    Question("src/booking/holds.py", "exact", frozenset({"holds-module"})),
    Question("SeatHoldExpired", "exact", frozenset({"holds-module"})),
    Question("how long do we keep a reservation", "paraphrase",
             frozenset({"hold-window", "holds-module"})),
    Question("which symbols are left out of booking reference numbers", "paraphrase",
             frozenset({"code-format"})),
    Question("at what moment is the card charged", "paraphrase",
             frozenset({"payment-capture"})),
    Question("which background task frees unpaid places", "paraphrase",
             frozenset({"hold-sweeper"})),
    Question("what does PAY-2207 mean for the customer's card", "mixed",
             frozenset({"payment-capture", "capture-module"})),
    Question("why did the reservation fail with BKG-4091", "mixed",
             frozenset({"error-catalogue", "holds-module"})),
)  # fmt: skip

# -- the embedding double -----------------------------------------------------------------------

CONCEPTS = {
    "hold": "held hold holds keep reservation reserved holding",
    "duration": "long minutes window duration time",
    "seat": "seat seats place places",
    "release": "releases release frees giving back expired releasing",
    "job": "job task background sweeper runs",
    "code": "codes code reference numbers confirmation",
    "symbol": "characters letters symbols alphabet",
    "omit": "never left out omitted used",
    "payment": "pays payment card cards charged captured capture authorised checkout",
    "customer": "traveller customer",
    "moment": "when moment issued",
    "refund": "refunded refunds refund cancelled",
    "notify": "email notification notifications sent delivery",
    "loyalty": "points loyalty credited",
    "baggage": "bag bags baggage kilograms",
    "error": "error fail failed raises catalogue",
}
_CONCEPT_OF = {word: name for name, words in CONCEPTS.items() for word in words.split()}
_ORDER = sorted(CONCEPTS)


def concepts(text: str) -> dict[str, int]:
    """Concepts of the plain words in a text. An identifier, path or code is opaque to it."""
    found: dict[str, int] = {}
    for token in re.findall(r"[A-Za-z0-9_./-]+", text):
        word = token.strip("./-")
        if word.isalpha() and (word.islower() or word.istitle()) and word.lower() in _CONCEPT_OF:
            name = _CONCEPT_OF[word.lower()]
            found[name] = found.get(name, 0) + 1
    return found


def concept_vector(text: str) -> list[float]:
    """A unit vector over the concept table. Identifiers and codes contribute nothing."""
    vector = [0.0] * DIMENSIONS
    for name, count in concepts(text).items():
        vector[_ORDER.index(name)] = 1.0 + math.log(count)
    vector[DIMENSIONS - 1] = 0.05  # never the zero vector
    norm = math.sqrt(sum(item * item for item in vector))
    return [item / norm for item in vector]


class CohereBedrock(FakeBedrock):
    """``bedrock-runtime``: scripted model replies, and Cohere Embed v4 from ``concept_vector``."""

    def __init__(self) -> None:
        super().__init__()
        self.embeddings: list[dict] = []
        self.fail_embedding: Exception | None = None

    def invoke_model(self, *, modelId, contentType, accept, body):  # noqa: N803
        request = json.loads(body)
        self.embeddings.append({"modelId": modelId, **request})
        if self.fail_embedding is not None:
            raise self.fail_embedding
        vectors = [concept_vector(text) for text in request["texts"]]
        reply = {"embeddings": {"float": vectors}, "response_type": "embeddings_by_type"}
        return {"body": io.BytesIO(json.dumps(reply).encode())}


# -- the rerank double --------------------------------------------------------------------------


def _opaque(text: str) -> set[str]:
    """The identifiers, paths and codes in a text: every token that is not a plain word."""
    found = set()
    for token in re.findall(r"[A-Za-z0-9_./-]+", text):
        word = token.strip("./-")
        if len(word) > 2 and not (word.isalpha() and (word.islower() or word.istitle())):
            found.add(word.lower())
    return found


def relevance(query: str, document: str) -> float:
    """A stand-in cross-encoder, 0..1: the share of the question's concepts and of its
    identifiers that the document contains. Unlike the embedding double it sees both."""
    wanted_concepts, wanted_terms = set(concepts(query)), _opaque(query)
    parts = []
    if wanted_concepts:
        parts.append(len(wanted_concepts & set(concepts(document))) / len(wanted_concepts))
    if wanted_terms:
        parts.append(len(wanted_terms & _opaque(document)) / len(wanted_terms))
    return round(sum(parts) / len(parts), 6) if parts else 0.0


class RerankDouble:
    """``bedrock-agent-runtime``: the ``Rerank`` operation, with scriptable failures."""

    def __init__(self, score=relevance) -> None:
        self.score, self.calls = score, []
        self.reply = None  # a callable(request) -> response, or an Exception to raise

    def rerank(self, **request):
        self.calls.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        if callable(self.reply):
            return self.reply(request)
        query = request["queries"][0]["textQuery"]["text"]
        texts = [
            source["inlineDocumentSource"]["textDocument"]["text"] for source in request["sources"]
        ]
        scored = sorted(
            ((self.score(query, text), index) for index, text in enumerate(texts)),
            key=lambda pair: (-pair[0], pair[1]),
        )
        limit = request["rerankingConfiguration"]["bedrockRerankingConfiguration"][
            "numberOfResults"
        ]
        return {
            "results": [
                {"index": index, "relevanceScore": score} for score, index in scored[:limit]
            ]
        }

    @property
    def documents(self) -> list[str]:
        """Every document text any call has sent."""
        return [
            source["inlineDocumentSource"]["textDocument"]["text"]
            for call in self.calls
            for source in call["sources"]
        ]


# -- loading the corpus -------------------------------------------------------------------------

INSERT = (
    "INSERT INTO knowledge.chunks (initiative_id, knowledge_source_id, source_class, repository, "
    "document_id, path, revision, content_sha256, chunk_index, ingestion_id, ingested_at, "
    "embedding_profile, language, content, embedding) VALUES "
    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now(), %s, %s, %s, %s::vector)"
)


def row(chunk: Chunk, *, profile: str = PROFILE, ingestion: str = "seed-1") -> tuple:
    return (
        chunk.initiative,
        chunk.source,
        "code" if chunk.is_code else "design_document",
        "travel-api" if chunk.is_code else None,
        None if chunk.is_code else chunk.path,
        chunk.path,
        chunk.revision,
        hashlib.sha256(chunk.text.encode()).hexdigest(),
        chunk.index,
        ingestion,
        profile,
        "python" if chunk.is_code else None,
        chunk.text,
        "[" + ",".join(repr(item) for item in concept_vector(chunk.text)) + "]",
    )


def load(database, chunks=CORPUS, **changes) -> None:
    connection = database.connect()
    try:
        cursor = connection.cursor()
        for chunk in chunks:
            cursor.execute(INSERT, row(chunk, **changes))
    finally:
        connection.close()


def key_of(chunk) -> str:
    """The corpus key of a returned chunk (travel-platform rows only)."""
    for candidate in CORPUS:
        if (
            candidate.initiative == chunk.metadata.initiative_id
            and candidate.source == chunk.metadata.knowledge_source_id
            and candidate.path == chunk.metadata.path
            and candidate.index == chunk.metadata.chunk_index
        ):
            return candidate.key
    raise AssertionError("a returned chunk is not in the corpus")

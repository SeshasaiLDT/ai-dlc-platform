# Hybrid knowledge retrieval

Knowledge retrieval can combine three things: the existing vector search, a BM25 lexical search, and a reranking model. It is off by default. A deployment that changes nothing keeps the semantic-only retrieval it has today.

Code: `ai_dlc.application.knowledge.hybrid` (pipeline), `ai_dlc.adapters.knowledge.pgvector` (both SQL statements), `ai_dlc.adapters.knowledge.rerank` and `cohere_query` (Bedrock), `infrastructure/database/knowledge-lexical.sql` (schema). Nothing described here has been applied to an AWS account.

## What a request does

1. **Authorize and resolve.** `KnowledgeService.retrieve` resolves the caller's initiative and each logical source to a Resource Binding, exactly as before. A refused source refuses the request, and nothing is searched.
2. **Search twice.** The same authorized queries go to a semantic leg (pgvector cosine distance) and a lexical leg (BM25). Both statements carry the initiative, source, mandatory and caller filters in `WHERE`, and the embedding profile. The question is embedded once per request, however many sources it names.
3. **Check every candidate.** Each row from either leg is compared with the required filters before anything else sees it. One row outside them fails the whole request with `knowledge_isolation_violation`.
4. **Fuse.** Reciprocal Rank Fusion merges the two ranked lists.
5. **Rerank.** If a reranking model is configured, the leading fused candidates go to Cohere Rerank 3.5 through the Bedrock `Rerank` API and come back reordered.
6. **Return** the requested `top_k` chunks with the attribution they were stored with. The response contract is unchanged.

## Lexical search: BM25 in PostgreSQL

### Why it is built this way

The dev cluster runs Aurora PostgreSQL 16.9. The [Aurora extension list](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraPostgreSQLReleaseNotes/AuroraPostgreSQL.Extensions.html) for 16.x offers no BM25 extension: `pg_search`, `pg_textsearch`, `vchord_bm25`, `rum` and `pgroonga` are all absent. PostgreSQL's own `ts_rank` and `ts_rank_cd` are not BM25: they use neither inverse document frequency nor corpus-average length.

So BM25 is computed in SQL from data the database keeps for it. This is Okapi BM25 itself, not an approximation:

```
score(chunk) = sum over question terms t of
               idf(t) * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl / avgdl))
idf(t)       = ln(1 + (N - df + 0.5) / (df + 0.5))        k1 = 1.2, b = 0.75
```

| Quantity | Where it comes from |
| --- | --- |
| `tf`, term frequency in the chunk | `knowledge.chunks.lexical_tf`, a `{"term": count}` map |
| `dl`, chunk length in terms | `knowledge.chunks.lexical_length` |
| `N`, `avgdl` | `knowledge.chunks_lexical_corpus`, one row per initiative, source and embedding profile |
| `df`, chunks containing the term | `knowledge.chunks_lexical_terms`, one row per initiative, source, profile and term |
| Which chunks to score | GIN index `chunks_lexical` over each chunk's distinct terms |

The test `test_sql_bm25_scores_equal_a_reference_implementation_of_the_formula` computes the same formula in Python over the same corpus and requires every score from the SQL to match it.

Choices worth knowing:

- **`idf` is the non-negative form** (as in Lucene), so a very common term never subtracts from a score.
- **A term counts once per question**, however often the question repeats it.
- **Statistics describe the authorized corpus and nothing wider.** The stored statistics are per initiative, source and embedding profile. A chunk another initiative stores changes neither `N` nor any `df` used for this one. The test `test_bm25_statistics_of_one_initiative_do_not_move_another_s_ranking` adds forty matching chunks to another initiative and shows identical scores.
- **A binding's mandatory filters narrow the statistics too.** If a binding restricts a source further, for example to one repository, the stored statistics describe more than the caller may read. `N`, `avgdl` and every `df` are then computed inside the statement, from exactly the chunks that match all mandatory filters; the stored statistics are not read. Chunks of another repository cannot move a score. The test `test_chunks_a_repository_filtered_binding_excludes_never_move_its_bm25_scores` adds excluded chunks of different number and length and requires identical scores.
- **No silent fallback to wider statistics.** If that computation does not finish within `lexical_timeout_ms`, the source gets no lexical candidates for the request, `lexical_scope_timeout` is recorded, and the semantic leg and the other sources carry on.
- **Caller filters narrow candidates, not statistics.** A `path_prefix` filter a caller adds still ranks with the `N` and `df` of everything the binding allows.
- **Scores from two sources are merged by value.** Their statistics differ, so this is the same approximation a multi-index search engine makes. Fusion uses ranks, which limits the effect.

### Tokenization

One function, `knowledge.lexical_terms`, tokenizes both chunks and questions, so they are always cut the same way. A chunk's `path` is tokenized together with its content: code does not contain its own file name, and questions often do.

| Input | Terms |
| --- | --- |
| `held for 17 minutes` | `held`, `17`, `minutes` |
| `hold-sweeper` | `hold-sweeper`, `hold`, `sweeper` |
| `BKG-4091` | `bkg-4091`, `bkg`, `4091` |
| `booking/confirmation_codes.py` | the whole path, `booking`, `confirmation_codes.py`, `confirmation_codes`, `confirmation`, `codes`, `py` |
| `generateConfirmationCode` | `generateconfirmationcode`, `generate`, `confirmation`, `code` |
| `HTTPServer` | `httpserver`, `http`, `server` |
| `hold.window.minutes` | the whole name, `hold`, `window`, `minutes` |

Rules: a token is a run of letters, digits and `_`, joined by single `.`, `/`, `:` or `-`. Each token yields itself, its parts between joiners, and the words inside each part (split at `_` and camelCase boundaries). Everything is lower-cased. One-letter terms (single digits are kept), terms over 128 characters and 36 English function words are dropped.

Limits: there is no stemming (`hold` and `holds` are different terms) and no typo tolerance. Those are what the semantic leg is for. Letter classes follow the database's locale; the stop list is English.

### Cost, measured

Local PostgreSQL 16 in Docker, one source holding 48,000 synthetic chunks of 150 words with a heavily skewed vocabulary. These are orders of magnitude, not Aurora measurements.

| Operation | Result |
| --- | --- |
| Apply the migration to a table that already holds 50,000 chunks | 0.05 s (no rewrite; indexes are created empty) |
| Backfill | about 1,000 chunks per second, measured without the vector index |
| Insert with the triggers and the three indexes | about 0.65 ms more per chunk |
| Query, terms found in about 100 chunks | 13 to 16 ms |
| Query, one term found in 99% of chunks | 240 ms |
| Query, ten terms including that one | 870 ms |
| Same queries, binding filtered to a repository of 36,000 of the chunks (statistics computed in the statement) | 16 ms, 135 ms, 540 ms |
| Same queries, binding filtered by a column the scope index does not cover (`source_class`) | 30 ms, 190 ms, 750 ms |
| GIN index / statistics table / scope index | 49 MB / 43 MB (160,000 distinct terms) / 3 MB, beside a 167 MB heap |

The trade-off is in the last three query rows. PostgreSQL has no top-k pruning for this (no WAND), so **cost grows with the number of chunks in the source that contain at least one question term**. What bounds it:

- at most `lexical_max_terms` (32) distinct question terms are scored, rarest first;
- the statement has its own timeout, `lexical_timeout_ms` (3,000);
- a statement never runs past the request's deadline either;
- on timeout the request continues with the semantic candidates and records `lexical_unavailable` (`lexical_scope_timeout` for a filtered binding).

A filtered binding costs about the same as the whole-source path. Its chunk count and total length come from the index `chunks_lexical_scope`, which covers initiative, source, profile and repository; a mandatory filter on another column reads those from the table instead, still inside the timeout.

That is comfortable for sources up to roughly 10^5 chunks. Beyond that, common words in a question would time the leg out. The options then are to skip terms above a document-frequency share (an approximation of BM25, not implemented) or to move lexical search to a search service. Neither is needed for `dev`, and neither was introduced.

## Fusion

Each leg contributes one list across all requested sources: best score first, ties broken by chunk identity, at most `candidates_per_leg` (30) entries. Then

```
fused(chunk) = sum over the legs that returned it of 1 / (rrf_k + rank)      rrf_k = 60
```

Ranks, not scores, so a cosine similarity and a BM25 score are never compared. Ties in the fused score are again broken by identity, so the same data always gives the same order.

**Identity** is the initiative, the logical source, repository or document, path, revision, chunk index, ingestion ID, embedding profile and content hash. A chunk found by both legs is one candidate. Two documents, two revisions or two chunk positions with identical text stay separate.

## Reranking

Bedrock `Rerank` (`bedrock-agent-runtime`), model `arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0`, one call per request.

- At most `rerank_candidates` (20) fused candidates are sent, each cut to `rerank_document_chars` (4,000), stopping early if the total would pass `rerank_input_chars` (60,000). The API's own limits are 1,000 documents and 32,000 characters each.
- Each document is the chunk's path, a blank line, then its text.
- Every document is asked back (`numberOfResults` equals the number sent), so the answer must be a complete ranking.
- The answer is used only if every index is an in-range integer, appears exactly once, and every score is a finite number. Each index is mapped back to the candidate that was sent. Returned document text is ignored.
- Reranked chunks carry the model's relevance score. Candidates beyond the shortlist follow in fused order with their fusion score; they are only reached when `top_k` exceeds the shortlist, and their scores are on a different scale. Order, not score, is the contract.

## When a stage fails

| Situation | Result | Recorded as |
| --- | --- | --- |
| Caller not authorized, source unknown or disabled | Request fails; nothing is searched or sent to a model | `authorization_failed`, `knowledge_source_not_found` |
| A returned row is outside the required filters | Request fails; nothing is reranked or returned | `knowledge_isolation_violation` |
| Semantic leg fails (embedding model or statement) | Lexical candidates are used | `semantic_unavailable` |
| Lexical leg fails, or the migration is not applied | Semantic candidates are used | `lexical_unavailable` |
| A leg is still running at the request budget | The other leg's candidates are used | `semantic_timeout`, `lexical_timeout` |
| A stage has no free worker or waiting place | The stage is skipped at once, without queueing | `semantic_busy`, `lexical_busy`, `rerank_busy` |
| BM25 for a filtered binding does not finish in time | That source gets no lexical candidates; other sources and the semantic leg are used | `lexical_scope_timeout` |
| Both legs fail | Request fails | `knowledge_unavailable` |
| Reranker errors or is throttled | Fused order | `rerank_unavailable` |
| Reranker exceeds `rerank_timeout_ms` | Fused order | `rerank_timeout` |
| Reranker answer is not a complete, valid ranking | Fused order | `rerank_invalid_response` |
| No budget left before reranking | Fused order | `rerank_skipped_no_budget` |

### Time and capacity

The whole request has a budget, `budget_ms` (8,000), and returns within it. A thread that is already inside a model or database call cannot be interrupted, so three things limit what a stalled dependency can hold:

- **Every stage knows the deadline.** No embedding call, database connection, source query or rerank call is started after it. It is checked again after the connection secret is read (or re-read after a rejected credential) and again after connecting; a connection opened too late is closed without a statement. A statement's timeout is the smaller of its own limit and the time left. The database connection waits at most the budget.
- **Retrieval has its own Bedrock client for embeddings.** One attempt waits at most `embedding_timeout_ms` (3,000) for a reply, after at most 2 seconds to connect, and there is a single retry. A stalled embedding therefore releases its worker within about 11 seconds. The shared generation client keeps its 120-second read timeout and is no longer used to embed, in semantic-only mode as well. The Rerank client makes one attempt bounded by `rerank_timeout_ms`.
- **Each stage has its own capacity.** Semantic, lexical and rerank each have `stage_workers` (8) threads and `stage_queue` (8) waiting places. Stalled embeddings fill only the semantic stage; lexical searches keep their workers. A full stage refuses new work immediately. Work that waited past its request's deadline, or that its request gave up on, is dropped unstarted when a worker reaches it, and keeps its waiting place until then. So requests that time out behind a stalled worker never let more work queue behind it: the backlog of a stage is at most `stage_workers` + `stage_queue`.

The test `test_overlapping_stalled_embeddings_leave_lexical_search_available_within_the_budget` holds every embedding call open and shows each overlapping request answering from the lexical leg inside its budget.

## Configuration

Terraform variables (stack `infrastructure/terraform/platform`), written to the agents as `AIDLC_DEPLOY_*`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `retrieval_mode` | `"semantic"` | `"hybrid"` turns on the lexical leg and fusion |
| `rerank_model_arn` | `""` | A Bedrock reranking model ARN turns on reranking. Requires `retrieval_mode = "hybrid"` |
| `retrieval_settings` | `{}` | Any of the bounds below |
| `embedding_model_id`, `embedding_dimensions`, `embedding_profile` | Titan V2, 1024, `titan-v2-1024` | Unchanged. A `cohere.embed-*` model ID now selects the Cohere request (`input_type: search_query`) |

`retrieval_settings` keys: `candidates_per_leg` 30, `rerank_candidates` 20, `rrf_k` 60, `budget_ms` 8000, `rerank_timeout_ms` 3000, `rerank_document_chars` 4000, `rerank_input_chars` 60000, `lexical_timeout_ms` 3000, `lexical_max_terms` 32, `embedding_timeout_ms` 3000, `stage_workers` 8, `stage_queue` 8. No stage timeout may exceed `budget_ms`. An unknown key or an out-of-range value stops the agent at start-up.

### Exact settings for `dev`

`dev.tfvars` already sets the first three lines. Add the last two:

```hcl
embedding_model_id   = "cohere.embed-v4:0"
embedding_dimensions = 1024
embedding_profile    = "cohere-embed-v4-1024"
retrieval_mode       = "hybrid"
rerank_model_arn     = "arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0"
```

The embedding profile must be the one the ingestion function writes (`ingestion_embedding_profile`). Rows under another profile are never compared.

### What Terraform changes when reranking is configured

- Agent roles that can read knowledge gain `bedrock:Rerank` and `bedrock:InvokeModel` on the reranking model's ARN. AWS documents `bedrock:Rerank` with resource `*`; the model is restricted by the second statement.
- An interface endpoint for `com.amazonaws.<region>.bedrock-agent-runtime` is added. The Rerank API is not served by the existing `bedrock-runtime` endpoint, and agents have no internet route.
- Nothing is added when `rerank_model_arn` is empty.

With `retrieval_mode = "hybrid"` alone there is no IAM or network change: the lexical leg uses the existing database connection and read-only role.

## Migration and rollout

Order matters only in one place: apply the schema before turning hybrid on. Turning it on first is safe but pointless; the lexical leg reports `lexical_unavailable` until the schema exists.

1. **Schema.** `scripts/deploy/platform.sh database`. It applies `knowledge.sql`, then `knowledge-lexical.sql`, then backfills, and only when the backfill is complete sets the reader credential. Note that this command rotates the reader credential, as it always has.
   - The migration adds two nullable columns, two statistics tables, five triggers, three indexes and seven functions. It does not rewrite `knowledge.chunks`, touch the embedding column or its index, or change a role. It is safe to run again.
   - The indexes are created while every row's lexical columns are still empty, so creating them is immediate. They fill during the backfill.
   - The backfill updates 500 chunks per statement until none are pending, and prints how many it changed.
   - **Locked rows.** The backfill skips rows another transaction has locked, typically an ingestion replacing a document, so a batch can change nothing while rows are still pending. The command checks the pending count before it calls the backfill complete. While rows remain and a batch changes none, it waits and retries: 2, 4, 8, 16 and 32 seconds, six idle batches in all (`AIDLC_BACKFILL_ATTEMPTS`, `AIDLC_BACKFILL_WAIT_SECONDS`). If rows are still locked after that it exits with an error that says how many are pending. No credential has been changed at that point. Run the command again when the other transaction has finished; it continues where it stopped. Each batch is its own short transaction; ingestion can run alongside. Every updated row is rewritten, so expect the table and its vector index to grow by up to the size of the backfilled rows until autovacuum reclaims the old versions, and expect the vector index, not the tokenizer, to set the pace on a large table.
   - From then on the triggers maintain everything on every insert, update and delete. The ingestion function needs no change and no new privilege.
2. **Check.** Through the RDS Data API:
   ```sql
   SELECT count(*) FILTER (WHERE lexical_tf IS NULL) AS pending, count(*) AS chunks FROM knowledge.chunks;
   SELECT * FROM knowledge.chunks_lexical_corpus;
   ```
   `pending` is 0, and each source's `chunk_count` equals its chunk count.
3. **Enable.** Add the settings above, then `platform.sh plan <build>` and `apply`. Review the plan: with reranking it adds one VPC endpoint and two policy statements per agent role and updates the agent runtimes' environment.
4. **Verify** with the labeled questions below.

### Rollback

Set `retrieval_mode = "semantic"` and `rerank_model_arn = ""`, plan and apply. Retrieval is then exactly the previous path; the lexical objects stay and are simply not read. That is the whole rollback in normal circumstances.

To remove the lexical objects as well (not required, and the triggers cost under a millisecond per ingested chunk), run this as the master user:

<!-- rollback-sql -->
```sql
DROP TRIGGER IF EXISTS chunks_lexical_fill ON knowledge.chunks;
DROP TRIGGER IF EXISTS chunks_lexical_inserted ON knowledge.chunks;
DROP TRIGGER IF EXISTS chunks_lexical_updated ON knowledge.chunks;
DROP TRIGGER IF EXISTS chunks_lexical_deleted ON knowledge.chunks;
DROP TRIGGER IF EXISTS chunks_lexical_truncated ON knowledge.chunks;
DROP INDEX IF EXISTS knowledge.chunks_lexical;
DROP INDEX IF EXISTS knowledge.chunks_lexical_pending;
DROP INDEX IF EXISTS knowledge.chunks_lexical_scope;
ALTER TABLE knowledge.chunks DROP COLUMN IF EXISTS lexical_tf;
ALTER TABLE knowledge.chunks DROP COLUMN IF EXISTS lexical_length;
DROP TABLE IF EXISTS knowledge.chunks_lexical_corpus;
DROP TABLE IF EXISTS knowledge.chunks_lexical_terms;
DROP FUNCTION IF EXISTS knowledge.lexical_backfill(integer);
DROP FUNCTION IF EXISTS knowledge.lexical_refresh_statistics();
DROP FUNCTION IF EXISTS knowledge.chunks_lexical_fill();
DROP FUNCTION IF EXISTS knowledge.chunks_lexical_statistics();
DROP FUNCTION IF EXISTS knowledge.chunks_lexical_truncated();
DROP FUNCTION IF EXISTS knowledge.lexical_keys(jsonb);
DROP FUNCTION IF EXISTS knowledge.lexical_terms(text)
```

Chunks, embeddings and the vector index are untouched, and the migration can be applied again afterwards. A test runs exactly this block.

### Repair

If the statistics are ever suspected of drifting, `SELECT knowledge.lexical_refresh_statistics()` recomputes them from the chunks. It reads the whole table and blocks writers (not readers) while it runs. The tests show the incremental statistics equal a full recomputation after inserts, replacements, updates, deletes and eight concurrent writers.

## Telemetry

One structured line per retrieval on logger `ai_dlc.knowledge`, and four catalog metrics:

| Metric | Labels |
| --- | --- |
| `knowledge.retrievals` | `initiative`, `mode` (`semantic`, `hybrid`, `hybrid_rerank`), `outcome` (`ok`, `degraded`, `failed`), `failure_domain` |
| `knowledge.retrieval.stage.duration_ms` | `initiative`, `stage` (`semantic`, `lexical`, `fuse`, `rerank`, `total`) |
| `knowledge.retrieval.candidates` | `initiative`, `stage` (`semantic`, `lexical`, `fused`, `rerank_input`, `returned`) |
| `knowledge.retrieval.degraded` | `initiative`, `reason` (the codes in the failure table) |

The log line adds the embedding model and profile, the reranking model, and whether reranking was applied. Neither carries the question, chunk text, source names, a model's reply or a credential; a test asserts it.

## Validation

### Tests

| Suite | Runs on | Covers |
| --- | --- | --- |
| `tests/test_hybrid_retrieval_postgres.py` | PostgreSQL 16 with pgvector; Bedrock doubles | The deployed composition end to end: exact matches, paraphrases, cross-source fusion, duplicates, ties, reranking, citations, isolation in both legs, fallbacks, semantic-only mode, the tool, telemetry, the migration, backfill, statistics, roles, rollback |
| `tests/test_hybrid_retrieval.py` | anywhere | Fusion arithmetic, bounds, reranker validation, timeouts and budget, configuration, the Rerank request checked against the SDK's service model |
| `tests/test_cohere_query_embedder.py` | anywhere | The `search_query` request and both response shapes |

The first suite needs `AIDLC_TEST_POSTGRES_URL` and `PGPASSWORD` for a disposable server (see `tests/support/postgres.py`) and is skipped without them. CI runs it in the `knowledge-store` job and fails if anything is skipped.

### Labeled evaluation

Ten questions over a Travel Platform corpus of fourteen chunks (the booking-confirmation note, the confirmation-code module, neighbours and distractors) plus two chunks of another initiative written to match every question. Four questions are exact identifiers (`BKG-4091`, `generate_confirmation_code`, the path of the holds module, `SeatHoldExpired`), four are paraphrases, two mix both.

| Mode | MRR | Recall@3 | MRR, exact | MRR, paraphrase | MRR, mixed |
| --- | --- | --- | --- | --- | --- |
| Semantic only | 0.64 | 0.55 | 0.21 | 1.00 | 0.75 |
| BM25 only | 0.62 | 0.60 | 1.00 | 0.06 | 1.00 |
| Fused (RRF) | 0.93 | 1.00 | 1.00 | 0.83 | 1.00 |
| Fused and reranked | 1.00 | 1.00 | 1.00 | 1.00 | 1.00 |

**How to read this.** The BM25 row is real: it is the SQL above on a real server. The embedding model and the reranker are test doubles (`tests/support/retrieval.py`). The embedding double knows a table of synonyms and treats every identifier as noise; the reranker double sees both. So the other three rows are **behaviour checks**: they show that each leg covers what the other misses and that fusion and reranking combine them as designed. They say nothing about how good Cohere Embed v4 or Rerank 3.5 are.

One ranking, for "at what moment is the card charged" (relevant: `payment-capture`):

| Mode | Top three |
| --- | --- |
| Semantic only | `payment-capture`, `error-catalogue`, `hold-window` |
| BM25 only | `baggage`, `refunds` (one contains "charged", the other "card"; the relevant note says "Cards" and "captured") |
| Fused | `baggage`, `refunds`, `payment-capture` |
| Fused and reranked | `payment-capture`, `hold-window`, `baggage` |

Fusion alone can put a lexical false friend first. Reranking is what corrects it.

### Measuring real quality and latency in `dev`

Not done; it needs the deployed models. After rollout:

1. Ingest the Travel Platform samples (see the ingestion runbook once that change is merged) and confirm `pending = 0`.
2. Ask the labeled questions through the Investigation agent in the console, or call `knowledge_search` directly, in each mode: `retrieval_mode = "semantic"`, then `"hybrid"` without `rerank_model_arn`, then with it. Each change is a plan and apply.
3. For each question record the returned `path` values in order and compute MRR and Recall@3 against the labels in `tests/support/retrieval.py`. The dev corpus is whatever was ingested, so use labels for chunks that exist there.
4. Read latency from `knowledge.retrieval.stage.duration_ms` by `stage` (p50 and p95), and the share of degraded requests from `knowledge.retrieval.degraded` by `reason`. In CloudWatch Logs Insights, on the agents' log groups:
   ```
   filter kind = "knowledge.retrieval"
   | stats count(*) as requests, pct(duration_ms.total, 50) as p50, pct(duration_ms.total, 95) as p95,
           pct(duration_ms.rerank, 95) as rerank_p95, pct(duration_ms.lexical, 95) as lexical_p95 by mode, outcome
   ```
5. Tune from evidence: `rerank_timeout_ms` from `rerank_p95`, `candidates_per_leg` and `rerank_candidates` from whether relevant chunks appear below the cut.

## Dependencies and open items

- **Knowledge ingestion (PR #52)** is a separate change, and neither needs the other's code: the lexical columns are filled by database triggers, whoever writes the rows, and the ingestion writer needs no new privilege. A trial merge of the two branches ran every test of both, including both PostgreSQL suites on one server. Whichever merges second has seven files to reconcile, all of them "keep both sides":
  - `scripts/deploy/platform.sh`: the SQL list in `database` becomes `knowledge.sql knowledge-ingestion.sql knowledge-lexical.sql`, and the lexical backfill stays before the credentials are set. The ingestion change's infrastructure test asserts the two-file list literally and must be updated to the three-file list.
  - `.github/workflows/quality-gates.yml`: one `knowledge-store` job that runs both PostgreSQL test files, and both sets of offline tests in the contract job.
  - `infrastructure/terraform/platform/variables.tf` and `staging.tfvars.example`, `README.md`, `tests/test_deployment_infrastructure.py`, `tests/test_operations_documentation.py`: adjacent additions.

  Both also add a Cohere module under `ai_dlc.adapters.knowledge` (`cohere.py` there, `cohere_query.py` here); they do not collide.
- **Model access.** Cohere Embed v4 and Cohere Rerank 3.5 must be enabled for the account in `us-east-1`. Enabling a third-party model is an account-level subscription step, done once by an administrator; agent roles are deliberately not given marketplace permissions.
- **Embedding invocation.** If the account must invoke Embed v4 through an inference profile, set `embedding_model_id` to the profile ID and add its ARN to `model_resource_arns`. Not verified against the account.
- **Not verified:** a Terraform plan against dev state, a live `Rerank` call, the `bedrock-agent-runtime` endpoint from an agent runtime, and the migration on Aurora itself. The SQL uses only core PostgreSQL features (PL/pgSQL, `jsonb`, GIN, statement triggers with transition tables), was run on PostgreSQL 16.16, and does not depend on the pgvector version.
- **Budgets.** Rerank calls are not counted by model governance, which tracks chat-model usage. Each request makes at most one, bounded as above; the metrics give the volume.

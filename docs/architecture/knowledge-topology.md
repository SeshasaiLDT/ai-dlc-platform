# Knowledge topology and retrieval metadata (AIDLC-101)

Status: **design, with a retrieval adapter**. The logical retrieval contract and its
isolation rules (`ai_dlc.application.knowledge`) and a pgvector adapter
(`ai_dlc.adapters.knowledge`, schema in `infrastructure/database/knowledge.sql`) are
implemented and tested against doubles. An S3-triggered ingestion function that writes this
metadata model is described in [knowledge ingestion](../operations/knowledge-ingestion.md);
it is not deployed.

## Boundary

Knowledge storage (PostgreSQL + pgvector) holds embedded chunks of source
material for retrieval. Operational state — workspaces, sessions, tasks,
executions, artifacts, traces, audit — lives in DynamoDB and S3
([operational state model](operational-state-model.md)) and is never stored in,
joined with, or looked up through pgvector. The knowledge package imports
nothing from the operational packages (a test enforces this). An artifact may
be *ingested* as a knowledge document; that copies content into the knowledge
store and creates no dependency in the other direction.

## Logical sources, physical locations

An Initiative Profile lists **logical knowledge sources** (`knowledge.sources[].id`,
e.g. `architecture`, `codebase`). Agents and callers name only those IDs.

A **Resource Binding** (`ResourceType.KNOWLEDGE`, per environment and
initiative) maps each logical source to a physical location:

| Binding field | Meaning |
| --- | --- |
| `connection_alias` | Which PostgreSQL instance/cluster (an alias, resolved to an endpoint and credentials by the deployment) |
| `table` | Chunk table |
| `namespace` | Schema or partition key value, when the location is separated that way |
| `isolation` | `dedicated_instance`, `separate_location` or `filtered_shared_location` |
| `mandatory_filters` | Metadata predicates every query must include |

Changing topology is a binding change. The profile, agents, prompts and the
retrieval request do not change. `tests/test_knowledge_retrieval.py` runs the
same request against all three isolation modes.

Supported layouts, all expressed with the fields above:

| Layout | Binding shape |
| --- | --- |
| Per-team/initiative instance | own `connection_alias`, `dedicated_instance` |
| Shared instance, table or schema per initiative | shared alias, `separate_location`, distinct `table`/`namespace` |
| Shared instance, shared table | shared alias and table, `filtered_shared_location`, mandatory `initiative_id` filter |
| Two company-wide stores (code, documents) | two aliases; each logical source binds to the store for its class, with either isolation mode inside it |
| Hybrid | any mix per logical source |

## Required chunk metadata

`ChunkMetadata` — required on every stored chunk in every layout, including
dedicated instances (so data can be moved between layouts and isolation can be
verified on the way out):

| Field | Purpose |
| --- | --- |
| `initiative_id` | Isolation and access filtering |
| `knowledge_source_id` | The logical source the chunk belongs to |
| `source_class` | `code`, `functional_concept`, `design_document`, `release_note`, `runbook`, `other` |
| `repository` **or** `document_id` | Source identity (exactly one; code requires `repository`) |
| `path` | File or section path |
| `revision` | Commit SHA, document version or release tag the chunk was cut from |
| `content_sha256`, `chunk_index` | Chunk identity; idempotent re-ingestion |
| `ingestion_id`, `ingested_at` | Which ingestion run wrote it |
| `embedding_profile` | Embedding model and dimension; vectors of different profiles are never compared |
| `language` | Optional |

Provenance is `repository`/`document_id` + `path` + `revision` +
`content_sha256` + `ingestion_id`. A chunk without them is not ingestible.

Access filtering today is at initiative and logical-source granularity: a
principal who may read source S in initiative I may read all its chunks.
Per-document ACLs inside a source are **not** in this model (open question 4).

## Retrieval port

```
KnowledgeService.retrieve(RetrievalRequest, principal) -> RetrievalResult
VectorSearch.search(PhysicalQuery) -> list[Hit]          # adapter seam, not implemented
```

`RetrievalRequest`: `initiative_id`, logical `sources`, `query`, `top_k`,
optional `filters` limited to `source_class`, `repository`, `document_id`,
`path_prefix`, `language`, `revision`.

Order of operations in `KnowledgeService.retrieve`:

1. Resolve trusted context for the authenticated principal and the requested
   initiative (active initiative, enabled membership). Failure →
   `authorization_failed`.
2. For **every** requested source, resolve its binding with
   `ResourceBindingRegistry.resolve(..., access=READ)`, which enforces profile
   scope and `knowledge.read`. Unknown, disabled, out-of-scope and unpermitted
   sources are all `knowledge_source_not_found`. One refused source refuses the
   whole request; nothing has been queried yet.
3. Build a `PhysicalQuery` per source from the binding. Only now do physical
   names exist, and only inside the service and adapter.
4. Query, verify, merge by score, truncate to `top_k`.

Results contain text, score and `ChunkMetadata`. They contain no connection,
table, schema or index name.

## Isolation rules

1. `initiative_id` (from trusted context) and `knowledge_source_id` are added
   to `required_filters` of every query **in every topology**. On a dedicated
   instance this is redundant by design.
2. Binding `mandatory_filters` are added. A binding filter that contradicts
   rule 1 is `knowledge_binding_invalid`. A `filtered_shared_location` binding
   without an `initiative_id` filter is refused (the registry also refuses to
   register one).
3. Callers cannot supply `initiative_id` or `knowledge_source_id`, cannot use
   filter fields outside the allowlist, and cannot contradict a mandatory
   filter.
4. The adapter must apply all filters **in the SQL `WHERE` clause of the
   nearest-neighbour query** — not after `LIMIT` (see index selection below).
5. The service re-checks every returned row against the required filters. Any
   mismatch → `knowledge_isolation_violation` and no rows are returned.
6. Recommended in the database as well (not implemented): PostgreSQL row-level
   security keyed on a session variable set from the trusted initiative, and a
   database role per connection alias with access only to its tables.

Rules 1–3 and 5 are implemented and tested. Rule 4 binds a future adapter;
rule 6 is infrastructure.

## Index selection and querying

Agents never name an index. The adapter derives everything from `PhysicalQuery`:

- **Which index**: PostgreSQL's planner picks it from the table and predicate.
  The schema must give it an index that matches each binding's isolation mode:
  - dedicated instance / table per initiative: one HNSW index per table;
  - schema or partition per initiative (`namespace`): list-partition the chunk
    table by `initiative_id` with an HNSW index per partition, so the
    initiative predicate prunes to one index;
  - shared table with filters: a single HNSW index is filtered *after* the
    graph walk, which can return fewer than `top_k` rows or miss close
    neighbours for a small tenant. Use partial HNSW indexes per initiative
    (few tenants), partitioning (many), or pgvector iterative scans
    (`hnsw.iterative_scan`, pgvector ≥ 0.8) with B-tree indexes on
    `initiative_id`, `knowledge_source_id`.
- **One embedding profile per index.** A vector column has one dimension and
  one distance operator class. A logical source has one current
  `embedding_profile`; re-embedding writes a new column/table and switches the
  binding.
- **Query parameters** (`hnsw.ef_search`, distance operator) belong to the
  adapter's configuration per connection alias, not to requests.

HNSW build parameters (`m`, `ef_construction`), `ef_search` and the pgvector
version are not chosen here; they need measurement on real data (open
question 2). The binding has no field for embedding profile or index hints
yet; adding `embedding_profile` to `KnowledgeBinding` is the expected follow-up
when the adapter is built.

### Hybrid retrieval

With `retrieval_mode = "hybrid"` the same authorized queries also run a BM25
statement over the same relation, and the two candidate lists are fused and
optionally reranked. Authorization, the required filters and the check of every
returned row are unchanged and apply to both statements. Lexical statistics are
kept per initiative and source, so a shared table does not share ranking. See
[Hybrid knowledge retrieval](../operations/hybrid-retrieval.md).

## Topology comparison

| | One shared table | Table/partition per initiative | Two company-wide clusters (code, documents) | Instance per team |
| --- | --- | --- | --- | --- |
| **Scale** | One large index; build time and memory grow with all tenants; re-index affects everyone | Index per initiative; sizes follow each tenant; many tenants → many indexes and catalog overhead | Each class scales separately (code churns far more than documents); inside each, one of the first two columns applies | Each team sized alone; no shared ceiling; most total capacity |
| **Security** | Isolation is a predicate; one missing filter leaks. Needs rules 1–5 and RLS | Structural separation plus filter; grants per table/schema possible | Separates by class, **not** by initiative; still needs per-initiative isolation inside | Strongest: network, credentials and data separated |
| **Operational ownership** | Platform team owns everything | Platform team; per-initiative maintenance (re-index, drop) is independent | Platform team, two systems to run; ownership can follow source type | Each team or the platform runs N instances; upgrades and backups multiply |
| **Query performance** | Filtered ANN recall risk for small tenants; noisy neighbours | Predictable per-tenant recall and latency; partition pruning | Tuning per class (dimensions, chunk size, `ef_search`); cross-class queries are two round trips merged in the service | Best isolation of load; no cross-team queries |
| **Cost** | Lowest | Low; slightly more storage/memory for many indexes | Two clusters minimum | Highest; idle capacity per team |
| **Fits** | Few small tenants, prototypes | Default for many initiatives on shared hardware | Organisation-wide code and document corpora with different lifecycles | Regulated or very large tenants |

No single layout is selected. The design keeps all of them reachable through
bindings so the choice can be made per initiative and changed later. A
plausible starting point — a shared instance with partition-per-initiative,
moving individual initiatives to dedicated instances when required — is a
recommendation to validate, not a decision (open question 1).

## Ingestion and retrieval by source class

Ingestion is out of scope here; these are the constraints the model places on it.

| Class | Identity and revision | Chunking | Update behaviour | Retrieval notes |
| --- | --- | --- | --- | --- |
| Code | `repository`, `path`, commit SHA | By symbol/file structure; `language` set | Per commit on the default branch: replace chunks of changed paths, delete removed ones | Filter by `repository`, `path_prefix`, `language`; answers should cite path and commit |
| Functional concepts | `document_id` (concept ID), version | One concept or section per chunk | On edit; old version's chunks removed | Usually combined with code hits; smaller `top_k` |
| Design documents | `document_id`, document version | By heading | On approval/publication of a new version | Cite document and version; an approved artifact may be the source |
| Release notes | `document_id` (release), tag | Per item | Append per release; rarely changed | Filter by `revision` (release) |
| Runbooks / other | `document_id`, version | By procedure/section | On edit | — |

Common rules:

- Ingestion writes with the same resolved binding (`access=WRITE`, a separate
  grant from read) and must set every `ChunkMetadata` field; `initiative_id`
  and `knowledge_source_id` come from the binding's key, never from the
  document.
- `(knowledge_source_id, repository|document_id, path, revision, chunk_index)`
  with `content_sha256` makes re-ingestion idempotent.
- Deleting a source or an initiative must delete its chunks; with partitions
  or dedicated tables that is a drop, with a shared table it is a filtered
  delete followed by index maintenance.
- Mixed-class queries are several logical sources in one request; the service
  merges by score. Scores from different embedding profiles are not comparable,
  so sources queried together should share a profile or be re-ranked (not
  designed here).

## Open questions (deployment decisions not made)

1. Initial topology and the criteria for moving an initiative to a dedicated
   instance.
2. pgvector version, HNSW parameters, embedding model and dimension, measured
   on representative data.
3. RDS vs Aurora PostgreSQL, sizing, network placement, credential delivery
   for connection aliases.
4. Whether access control finer than logical source (per repository or
   document ACLs) is required; it would add an ACL field to `ChunkMetadata`
   and a filter derived from the principal.
5. Ingestion pipeline ownership, triggers (webhook, schedule, EventBridge) and
   deletion/retention policy.
6. Hybrid lexical + vector search and re-ranking.

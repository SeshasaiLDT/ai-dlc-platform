-- Knowledge store schema for the pgvector retrieval adapter (ai_dlc.adapters.knowledge.pgvector).
--
-- One table can hold several initiatives (filtered_shared_location). Isolation is then the
-- adapter's WHERE clause on initiative_id and knowledge_source_id, re-checked on every returned
-- row by the knowledge service. The columns are ChunkMetadata, one for one.
--
-- Applied by scripts/deploy/bootstrap-database.sh, one statement at a time, split on lines that
-- contain only "--;". Every statement is safe to run again.

CREATE EXTENSION IF NOT EXISTS vector
--;
CREATE SCHEMA IF NOT EXISTS knowledge
--;
CREATE TABLE IF NOT EXISTS knowledge.chunks (
    chunk_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    initiative_id       text        NOT NULL,
    knowledge_source_id text        NOT NULL,
    source_class        text        NOT NULL,
    repository          text,
    document_id         text,
    path                text,
    revision            text        NOT NULL,
    content_sha256      char(64)    NOT NULL,
    chunk_index         integer     NOT NULL CHECK (chunk_index >= 0),
    ingestion_id        text        NOT NULL,
    ingested_at         timestamptz NOT NULL,
    embedding_profile   text        NOT NULL,
    language            text,
    content             text        NOT NULL,
    embedding           vector(1024) NOT NULL,
    CHECK ((repository IS NULL) <> (document_id IS NULL))
)
--;
-- Filters first: the planner can narrow to one initiative and source before ordering.
CREATE INDEX IF NOT EXISTS chunks_scope
    ON knowledge.chunks (initiative_id, knowledge_source_id, embedding_profile)
--;
-- Approximate nearest neighbour by cosine distance. With a shared index, a filtered query uses
-- hnsw.iterative_scan (pgvector 0.8+) so a selective filter still returns top_k rows.
CREATE INDEX IF NOT EXISTS chunks_embedding
    ON knowledge.chunks USING hnsw (embedding vector_cosine_ops)
--;
-- The role the agents connect as: read-only, this schema only. Its password is set by the
-- bootstrap script and stored only in Secrets Manager.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aidlc_reader') THEN
        CREATE ROLE aidlc_reader LOGIN;
    END IF;
END
$$
--;
REVOKE ALL ON SCHEMA public FROM aidlc_reader
--;
GRANT USAGE ON SCHEMA knowledge TO aidlc_reader
--;
GRANT SELECT ON knowledge.chunks TO aidlc_reader
--;
ALTER ROLE aidlc_reader SET default_transaction_read_only = on

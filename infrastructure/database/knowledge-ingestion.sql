-- Ingestion state and the writer role for the knowledge ingestion Lambda
-- (ai_dlc.adapters.knowledge.ingestion_store). Applied after knowledge.sql by
-- `scripts/deploy/platform.sh database`, one statement at a time, split on lines that contain
-- only "--;". Every statement is safe to run again.
--
-- Additive only: knowledge.chunks is not altered, dropped, rebuilt or re-indexed, so this
-- applies to a schema that already holds chunks. Nothing here can fail on existing rows.
--
-- One row per ingested object and embedding profile: the revision that is published now.
-- The ingestion transaction locks this row, compares S3 sequencers (only ever for the same
-- bucket and key, which is the primary key), and replaces the object's chunks and this row
-- together. ingestion_id names exactly the rows that publication wrote; chunk_relation and the
-- scope columns record where. A later revision deletes those rows and no others, even if the
-- route configuration has changed since, and a first publication deletes nothing.

CREATE TABLE IF NOT EXISTS knowledge.ingested_objects (
    bucket              text        NOT NULL,
    object_key          text        NOT NULL,
    embedding_profile   text        NOT NULL,
    sequencer           text        NOT NULL,
    revision            text        NOT NULL,
    object_sha256       char(64)    NOT NULL,
    ingestion_id        text        NOT NULL,
    chunk_count         integer     NOT NULL CHECK (chunk_count > 0),
    chunk_relation      text        NOT NULL,
    initiative_id       text        NOT NULL,
    knowledge_source_id text        NOT NULL,
    repository          text,
    document_id         text,
    path                text        NOT NULL,
    published_at        timestamptz NOT NULL,
    PRIMARY KEY (bucket, object_key, embedding_profile),
    CHECK ((repository IS NULL) <> (document_id IS NULL))
)
--;
-- The role the ingestion Lambda connects as. It can replace chunks and keep its own state;
-- it cannot change the schema, and it is the only role with write access. Its password is set
-- by the deploy script and stored only in Secrets Manager, under a name agent roles cannot read.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'aidlc_ingest_writer') THEN
        CREATE ROLE aidlc_ingest_writer LOGIN;
    END IF;
END
$$
--;
REVOKE ALL ON SCHEMA public FROM aidlc_ingest_writer
--;
GRANT USAGE ON SCHEMA knowledge TO aidlc_ingest_writer
--;
-- SELECT is needed by DELETE ... WHERE. There is no UPDATE: a revision is replaced, not edited.
GRANT SELECT, INSERT, DELETE ON knowledge.chunks TO aidlc_ingest_writer
--;
GRANT SELECT, INSERT, UPDATE ON knowledge.ingested_objects TO aidlc_ingest_writer

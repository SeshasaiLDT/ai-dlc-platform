-- Lexical (BM25) search over knowledge.chunks, for hybrid retrieval
-- (ai_dlc.adapters.knowledge.pgvector.build_lexical_statement).
--
-- Applied after knowledge.sql, one statement at a time, split on lines that contain only "--;".
-- Every statement is safe to run again.
--
-- Additive only. Two nullable columns are added (a catalog change: no rewrite, no long lock),
-- the embedding column and its index are not touched, and no existing row changes until the
-- backfill function is called. A chunk whose lexical columns are still NULL is simply not part
-- of the lexical corpus yet: it is neither a candidate nor counted in the statistics.
--
-- What BM25 needs, and where it lives:
--   term frequency     chunks.lexical_tf        {"term": occurrences} for one chunk
--   document length    chunks.lexical_length    number of terms in the chunk
--   candidate lookup   chunks_lexical           GIN index over the chunk's distinct terms
--   corpus size, avgdl chunks_lexical_corpus    one row per initiative, source and profile
--   document frequency chunks_lexical_terms     one row per initiative, source, profile, term
--
-- Statistics are kept per initiative and knowledge source, never across them, so what one
-- initiative stores cannot change another's ranking. Triggers keep all of it in step with
-- every insert, update and delete, whoever writes: no writer has to know lexical search exists.

ALTER TABLE knowledge.chunks ADD COLUMN IF NOT EXISTS lexical_tf jsonb
--;
ALTER TABLE knowledge.chunks ADD COLUMN IF NOT EXISTS lexical_length integer
--;
-- The tokenizer, used for chunks and for questions alike, so both are always cut the same way.
--
-- 1. A token is a run of letters, digits and "_" joined by single ".", "/", ":" or "-":
--    `hold-sweeper`, `BKG-4091`, `src/booking/confirmation_codes.py`, `hold.window.minutes`.
-- 2. Each token yields itself, its parts between those joiners (`confirmation_codes.py` gives
--    `confirmation_codes` and `py`), and the words inside each part, split at "_" and at
--    camelCase boundaries (`holdSweeper` gives `hold`, `sweeper`). One occurrence in the text
--    counts each distinct form once.
-- 3. Everything is lower-cased. Terms of one letter, terms over 128 characters and a short
--    list of English function words are dropped. There is no stemming: `hold` and `holds`
--    are different terms, as are an identifier and its misspelling.
--
-- plpgsql rather than SQL so the statement is planned once per session, not once per chunk:
-- about 0.2 ms for a 150-word chunk instead of several milliseconds.
CREATE OR REPLACE FUNCTION knowledge.lexical_terms(input text) RETURNS text[]
LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE
AS $function$
DECLARE
    terms text[];
BEGIN
    SELECT coalesce(array_agg(term ORDER BY position, term), '{}')
      INTO terms
      FROM (
          SELECT DISTINCT found.position, lower(form) AS term
            FROM regexp_matches(input, '([[:alnum:]_]+(?:[./:-][[:alnum:]_]+)*)', 'g')
                 WITH ORDINALITY AS found(match, position)
           CROSS JOIN LATERAL (
                 SELECT found.match[1] AS form
                 UNION ALL
                 SELECT regexp_split_to_table(found.match[1], '[./:-]')
                  WHERE found.match[1] ~ '[./:-]'
                 UNION ALL
                 SELECT regexp_split_to_table(
                            regexp_replace(
                                regexp_replace(found.match[1],
                                               '([[:lower:][:digit:]])([[:upper:]])', '\1_\2', 'g'),
                                '([[:upper:]])([[:upper:]][[:lower:]])', '\1_\2', 'g'),
                            '[._/:-]+')
                  WHERE found.match[1] ~ '[._/:-]|[[:lower:][:digit:]][[:upper:]]|[[:upper:]]{2}[[:lower:]]'
           ) AS forms
      ) AS distinct_terms
     WHERE (length(term) BETWEEN 2 AND 128 OR term ~ '^[0-9]$')
       AND term <> ALL (ARRAY[
           'an', 'and', 'are', 'as', 'at', 'be', 'by', 'can', 'do', 'does', 'for', 'from', 'how',
           'if', 'in', 'is', 'it', 'its', 'of', 'on', 'or', 'that', 'the', 'this', 'to', 'was',
           'we', 'what', 'when', 'where', 'which', 'who', 'why', 'will', 'with', 'you']);
    RETURN terms;
END
$function$
--;
-- The distinct terms of a chunk, as the array the GIN index is built over.
CREATE OR REPLACE FUNCTION knowledge.lexical_keys(frequencies jsonb) RETURNS text[]
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
AS $function$
    SELECT ARRAY(SELECT jsonb_object_keys(frequencies))
$function$
--;
CREATE TABLE IF NOT EXISTS knowledge.chunks_lexical_corpus (
    initiative_id       text    NOT NULL,
    knowledge_source_id text    NOT NULL,
    embedding_profile   text    NOT NULL,
    chunk_count         bigint  NOT NULL DEFAULT 0,
    total_length        bigint  NOT NULL DEFAULT 0,
    PRIMARY KEY (initiative_id, knowledge_source_id, embedding_profile)
)
--;
CREATE TABLE IF NOT EXISTS knowledge.chunks_lexical_terms (
    initiative_id       text    NOT NULL,
    knowledge_source_id text    NOT NULL,
    embedding_profile   text    NOT NULL,
    term                text    NOT NULL,
    document_frequency  bigint  NOT NULL DEFAULT 0,
    PRIMARY KEY (initiative_id, knowledge_source_id, embedding_profile, term)
)
--;
-- Fills the lexical columns of a row from its path and content. Runs for every insert and
-- update, so a writer cannot store frequencies that disagree with the text.
CREATE OR REPLACE FUNCTION knowledge.chunks_lexical_fill() RETURNS trigger
LANGUAGE plpgsql
AS $function$
DECLARE
    terms text[] := knowledge.lexical_terms(coalesce(NEW.path, '') || E'\n' || NEW.content);
BEGIN
    NEW.lexical_length := cardinality(terms);
    NEW.lexical_tf := (
        SELECT coalesce(jsonb_object_agg(counted.term, counted.occurrences), '{}'::jsonb)
          FROM (SELECT term, count(*) AS occurrences FROM unnest(terms) AS term GROUP BY term)
               AS counted);
    RETURN NEW;
END
$function$
--;
-- Applies one statement's changes to the statistics. It runs with its owner's rights, so the
-- role that writes chunks needs no privilege on the statistics tables.
--
-- The corpus row is written first and in a fixed order: it is the lock that serializes writers
-- of one initiative, source and profile, so two transactions can never take term rows in
-- conflicting orders. Counts are clamped at zero instead of constrained, so a statistic that
-- has drifted can never make a delete or an ingestion fail; lexical_refresh_statistics repairs.
CREATE OR REPLACE FUNCTION knowledge.chunks_lexical_statistics() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
DECLARE
    -- Fixed text chosen by the trigger event; nothing from a row is ever part of a statement.
    changed text := CASE TG_OP
        WHEN 'INSERT' THEN 'SELECT 1 AS sign, n.* FROM new_rows AS n'
        WHEN 'DELETE' THEN 'SELECT -1 AS sign, o.* FROM old_rows AS o'
        ELSE 'SELECT 1 AS sign, n.* FROM new_rows AS n '
             'UNION ALL SELECT -1 AS sign, o.* FROM old_rows AS o'
    END;
BEGIN
    EXECUTE format($statement$
        INSERT INTO knowledge.chunks_lexical_corpus AS corpus
               (initiative_id, knowledge_source_id, embedding_profile, chunk_count, total_length)
        SELECT initiative_id, knowledge_source_id, embedding_profile,
               sum(sign), sum(sign * lexical_length)
          FROM (%s) AS changed
         WHERE lexical_tf IS NOT NULL
         GROUP BY 1, 2, 3
         ORDER BY 1, 2, 3
        ON CONFLICT (initiative_id, knowledge_source_id, embedding_profile) DO UPDATE
           SET chunk_count = GREATEST(corpus.chunk_count + excluded.chunk_count, 0),
               total_length = GREATEST(corpus.total_length + excluded.total_length, 0)
    $statement$, changed);
    EXECUTE format($statement$
        INSERT INTO knowledge.chunks_lexical_terms AS terms
               (initiative_id, knowledge_source_id, embedding_profile, term, document_frequency)
        SELECT initiative_id, knowledge_source_id, embedding_profile, term, sum(sign)
          FROM (%s) AS changed
         CROSS JOIN LATERAL jsonb_object_keys(changed.lexical_tf) AS term
         WHERE lexical_tf IS NOT NULL
         GROUP BY 1, 2, 3, 4
        HAVING sum(sign) <> 0
         ORDER BY 1, 2, 3, 4
        ON CONFLICT (initiative_id, knowledge_source_id, embedding_profile, term) DO UPDATE
           SET document_frequency = GREATEST(terms.document_frequency + excluded.document_frequency, 0)
    $statement$, changed);
    IF TG_OP <> 'INSERT' THEN
        -- A term no chunk of the scope contains any more leaves the statistics.
        EXECUTE format($statement$
            DELETE FROM knowledge.chunks_lexical_terms AS terms
             USING (SELECT DISTINCT initiative_id, knowledge_source_id, embedding_profile, term
                      FROM (%s) AS changed
                     CROSS JOIN LATERAL jsonb_object_keys(changed.lexical_tf) AS term
                     WHERE lexical_tf IS NOT NULL AND sign < 0) AS removed
             WHERE terms.initiative_id = removed.initiative_id
               AND terms.knowledge_source_id = removed.knowledge_source_id
               AND terms.embedding_profile = removed.embedding_profile
               AND terms.term = removed.term
               AND terms.document_frequency <= 0
        $statement$, changed);
    END IF;
    RETURN NULL;
END
$function$
--;
CREATE OR REPLACE FUNCTION knowledge.chunks_lexical_truncated() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $function$
BEGIN
    DELETE FROM knowledge.chunks_lexical_corpus;
    DELETE FROM knowledge.chunks_lexical_terms;
    RETURN NULL;
END
$function$
--;
CREATE OR REPLACE TRIGGER chunks_lexical_fill
    BEFORE INSERT OR UPDATE ON knowledge.chunks
    FOR EACH ROW EXECUTE FUNCTION knowledge.chunks_lexical_fill()
--;
CREATE OR REPLACE TRIGGER chunks_lexical_inserted
    AFTER INSERT ON knowledge.chunks
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION knowledge.chunks_lexical_statistics()
--;
CREATE OR REPLACE TRIGGER chunks_lexical_updated
    AFTER UPDATE ON knowledge.chunks
    REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION knowledge.chunks_lexical_statistics()
--;
CREATE OR REPLACE TRIGGER chunks_lexical_deleted
    AFTER DELETE ON knowledge.chunks
    REFERENCING OLD TABLE AS old_rows
    FOR EACH STATEMENT EXECUTE FUNCTION knowledge.chunks_lexical_statistics()
--;
CREATE OR REPLACE TRIGGER chunks_lexical_truncated
    AFTER TRUNCATE ON knowledge.chunks
    FOR EACH STATEMENT EXECUTE FUNCTION knowledge.chunks_lexical_truncated()
--;
-- Candidate lookup: the chunks that contain at least one of the question's terms. Built while
-- every row's lexical_tf is still NULL, so on an existing table it is created empty and fills
-- as the backfill proceeds.
CREATE INDEX IF NOT EXISTS chunks_lexical
    ON knowledge.chunks USING gin (knowledge.lexical_keys(lexical_tf))
--;
-- A binding restricted to one repository scores with statistics of that repository's chunks
-- only, computed when it is queried. This lets their count and total length be read from the
-- index alone. Like the index above it is created empty on an existing table.
CREATE INDEX IF NOT EXISTS chunks_lexical_scope
    ON knowledge.chunks (initiative_id, knowledge_source_id, embedding_profile, repository)
    INCLUDE (lexical_length) WHERE lexical_tf IS NOT NULL
--;
-- The rows the backfill has still to visit. Empty once it has finished.
CREATE INDEX IF NOT EXISTS chunks_lexical_pending
    ON knowledge.chunks (chunk_id) WHERE lexical_tf IS NULL
--;
-- Brings existing chunks into the lexical corpus, a bounded batch per call, and returns how
-- many it changed: call it until it returns 0. Each call is one short transaction. Rows locked
-- by a concurrent writer are skipped and picked up by a later call.
CREATE OR REPLACE FUNCTION knowledge.lexical_backfill(batch_size integer DEFAULT 500)
RETURNS integer
LANGUAGE plpgsql
AS $function$
DECLARE
    changed integer;
BEGIN
    UPDATE knowledge.chunks SET content = content
     WHERE chunk_id IN (
           SELECT chunk_id FROM knowledge.chunks
            WHERE lexical_tf IS NULL
            ORDER BY chunk_id
            LIMIT GREATEST(1, LEAST(coalesce(batch_size, 500), 5000))
              FOR UPDATE SKIP LOCKED);
    GET DIAGNOSTICS changed = ROW_COUNT;
    RETURN changed;
END
$function$
--;
-- Recomputes every statistic from the chunks themselves. A repair tool, not part of normal
-- operation: it reads the whole table and holds off writers (not readers) while it runs.
CREATE OR REPLACE FUNCTION knowledge.lexical_refresh_statistics() RETURNS void
LANGUAGE plpgsql
AS $function$
BEGIN
    LOCK TABLE knowledge.chunks IN SHARE ROW EXCLUSIVE MODE;
    DELETE FROM knowledge.chunks_lexical_corpus;
    DELETE FROM knowledge.chunks_lexical_terms;
    INSERT INTO knowledge.chunks_lexical_corpus
    SELECT initiative_id, knowledge_source_id, embedding_profile, count(*), sum(lexical_length)
      FROM knowledge.chunks
     WHERE lexical_tf IS NOT NULL
     GROUP BY 1, 2, 3;
    INSERT INTO knowledge.chunks_lexical_terms
    SELECT initiative_id, knowledge_source_id, embedding_profile, term, count(*)
      FROM knowledge.chunks CROSS JOIN LATERAL jsonb_object_keys(lexical_tf) AS term
     WHERE lexical_tf IS NOT NULL
     GROUP BY 1, 2, 3, 4;
END
$function$
--;
REVOKE ALL ON FUNCTION knowledge.lexical_backfill(integer) FROM PUBLIC
--;
REVOKE ALL ON FUNCTION knowledge.lexical_refresh_statistics() FROM PUBLIC
--;
REVOKE ALL ON FUNCTION knowledge.chunks_lexical_statistics() FROM PUBLIC
--;
REVOKE ALL ON FUNCTION knowledge.chunks_lexical_truncated() FROM PUBLIC
--;
-- The agents' read-only role reads the statistics it ranks with. It can change none of this.
GRANT SELECT ON knowledge.chunks_lexical_corpus, knowledge.chunks_lexical_terms TO aidlc_reader

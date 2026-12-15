# Knowledge Ingestion: S3 to pgvector

Status: **built and tested offline and against local PostgreSQL with pgvector. Not deployed.** No Terraform in this document has been planned or applied against an AWS account, and no request has been sent to Amazon Bedrock. The first target is the `dev` environment in `us-east-1`.

A separate Lambda function ingests code and documents uploaded to an intake bucket, chunks them, embeds the chunks with Cohere Embed v4 on Amazon Bedrock and writes them to `knowledge.chunks` in the existing Aurora PostgreSQL cluster, where the capability agents already retrieve from.

```
S3 intake bucket ──ObjectCreated──▶ Lambda (private subnets)
   (versioned)                        1. route from deployment configuration
                                      2. read the event's exact object version
                                      3. extract text, chunk
                                      4. Bedrock: cohere.embed-v4:0, search_document, 1024 floats
                                      5. validate every vector
                                      6. one transaction: replace the object's chunks
                                                    │
                                                    ▼
                                   Aurora PostgreSQL: knowledge.chunks, knowledge.ingested_objects
```

| Part | Where |
| --- | --- |
| Routing, extraction, chunking, orchestration | `src/ai_dlc/application/knowledge/ingestion/` |
| Cohere embedder, S3 reader, PostgreSQL store | `src/ai_dlc/adapters/knowledge/cohere.py`, `src/ai_dlc/adapters/knowledge/s3_source.py`, `src/ai_dlc/adapters/knowledge/ingestion_store.py` |
| Configuration, composition, Lambda handler | `src/ai_dlc/deployment/ingestion.py`, `src/ai_dlc/deployment/ingestion_entry.py` |
| State table and writer role | `infrastructure/database/knowledge-ingestion.sql` |
| Bucket notification, function, identity, network, failure handling | `infrastructure/terraform/platform/ingestion.tf` |
| Image | `infrastructure/images/ingestion.Dockerfile` |
| Sample configuration | `infrastructure/terraform/platform/ingestion.dev.tfvars.example` |
| Sample inputs | `configs/ingestion/samples/` |

## What can be uploaded

A format is chosen by file name only. Anything else is rejected and logged; nothing is guessed from content.

| Route kind | Accepted | Chunked as |
| --- | --- | --- |
| Document route (any `source_class` except `code`) | `.md`, `.markdown` | Markdown sections (ATX headings outside fenced code) |
| | `.txt` | Paragraphs |
| Code route (`source_class = "code"`) | `.py .js .jsx .mjs .ts .tsx .java .kt .go .rs .rb .php .cs .c .h .cpp .hpp .swift .scala .sh .sql .tf .yaml .yml .json .toml .html .css .xml`, `Dockerfile`, `Makefile` | Whole lines |
| | `.md`, `.markdown`, `.txt` (for example a repository's README) | As above |

Every file must be UTF-8 text (a byte-order mark is accepted; NUL and other control characters are not). One object is one file.

Not supported: PDF, DOCX and other binary formats, OCR, and archives (`.zip`, `.tar`). The repository ships no document-parsing dependency, so none was added for this change. Extraction is one table in `src/ai_dlc/application/knowledge/ingestion/extraction.py`: a new format is an extractor function and an entry there.

Limits, all configurable through `ingestion_limits`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `chunk_chars` | 2000 | Longest chunk, in characters (200 to 8000) |
| `chunk_overlap_chars` | 200 | Lines repeated between pieces of a block too long for one chunk (at most half of `chunk_chars`) |
| `max_object_bytes` | 1048576 | Larger objects are rejected. The limit is enforced while reading; the size in the event is only a hint |
| `max_chunks` | 500 | Objects that would produce more are rejected |
| `embed_batch_size` | 48 | Texts per Bedrock request (the model accepts at most 96) |

Chunking is deterministic: the same bytes and settings give the same chunks with the same indices on every retry and replay. Uploaded content is treated as data. It is decoded and split; it is never interpreted, and it cannot change where it is stored.

## Routing and attribution

`ingestion_routes` maps an intake prefix to an initiative, a logical knowledge source, a source class and, for code, a repository. That configuration is the only thing that decides attribution. The object's content and its user-defined metadata are never read for it, and a key outside every prefix is rejected. Prefixes may not overlap.

At start-up the function checks each route against the trusted seed and refuses to run if the initiative is unknown, the knowledge source is not enabled, a code route's repository is not one of the initiative's repositories, the source has no knowledge Resource Binding on `ingestion_connection_alias`, or the route could not satisfy the binding's mandatory filters. The table that is written is the one the binding names, which is the one retrieval reads.

| `ChunkMetadata` field | Document route | Code route |
| --- | --- | --- |
| `initiative_id`, `knowledge_source_id`, `source_class` | From the route | From the route |
| `document_id` | Object key below the route prefix | null |
| `repository` | null | From the route |
| `path` | Object key below the route prefix | Object key below the route prefix (the source path) |
| `revision` | S3 version ID of the object | S3 version ID of the object |
| `content_sha256` | SHA-256 of the chunk's text | same |
| `chunk_index` | Position of the chunk in the object, from 0 | same |
| `ingestion_id` | `s3-` plus a hash of bucket, key, version ID and embedding profile | same |
| `ingested_at` | UTC time of the publish | same |
| `embedding_profile` | `cohere-embed-v4-1024` | same |
| `language` | null | From the file name, for example `python` |

The revision is the S3 version ID because it is immutable and names exactly the bytes that were read; the intake bucket is versioned, and an object without a version ID is rejected. For code this is the version of the uploaded file, not a commit SHA: single files are uploaded, and nothing trustworthy says which commit they came from. The SHA-256 of the whole object is recorded in `knowledge.ingested_objects`.

For the sample routes, `travel-platform/architecture/booking-confirmation.md` becomes `initiative_id=travel-platform`, `knowledge_source_id=architecture`, `source_class=design_document`, `document_id=booking-confirmation.md`; and `travel-platform/codebase/travel-api/src/travel_api/confirmation_codes.py` becomes `knowledge_source_id=codebase`, `source_class=code`, `repository=travel-api`, `path=src/travel_api/confirmation_codes.py`.

## Embedding

The function calls Bedrock Runtime in the stack's region with model ID `cohere.embed-v4:0` and this body, and nothing else:

```json
{"texts": ["..."], "input_type": "search_document", "embedding_types": ["float"], "output_dimension": 1024}
```

Both documented response shapes are accepted: `{"embeddings": {"float": [[...]]}}` and `{"embeddings": [[...]]}`. Before any database write the whole result is checked: one vector per text in input order, 1,024 values each, every value a finite number. Throttling, timeouts and service errors are retried with backoff up to `embed_max_attempts` (4) and never past the invocation's remaining time less 45 seconds, which is kept for the publish. SDK retries are off so attempts are counted once.

**Retrieval must use the same space.** Queries have to be embedded by the same model with `input_type: search_query`, `output_dimension: 1024`, under profile `cohere-embed-v4-1024`. See [Prerequisites](#prerequisites-and-open-items): the platform's query embedder does this when `embedding_model_id` is a Cohere Embed model.

## Replays, ordering and failures

`knowledge.ingested_objects` holds one row per bucket, key and embedding profile: the revision published now. A publish is one transaction:

1. take an advisory lock for the object and profile and lock its row;
2. compare with the row: the same version ID is a **duplicate**; a sequencer that is not newer is **superseded**; both write nothing;
3. otherwise delete the rows this object's previous publication wrote, insert the complete new set and update the row;
4. commit.

The delete in step 3 is scoped to ownership, not to the logical source. It removes only rows whose `ingestion_id` is the one recorded for this bucket, key and profile, in the table and scope recorded with it. A first publication of an object deletes nothing. Chunks written by a different S3 object are never removed, even when two prefixes feed one logical source and both objects end up with the same `document_id` and `path`, and neither are chunks that were loaded into the table by other means. When a route is reconfigured, the next version of an object is written to the new source and its old rows are removed from the old one.

So replaying an object version, or delivering it twice at once, leaves one set of chunks; an older event arriving late never replaces a newer revision; and a failure at any point rolls back, leaving the previously published revision in place. Readers see the old set or the new set, never a mixture. S3 sequencers are compared only between events of the same key, as S3 defines them. Bedrock is called before the transaction starts, never inside it.

| Outcome (log field `outcome`) | Meaning | Retried |
| --- | --- | --- |
| `published` | The object's chunks were replaced | |
| `duplicate` | This version is already published | |
| `superseded` | A newer version of this key is published | |
| `skipped` | A folder placeholder (key ending in `/`) | |
| `rejected` | The input cannot be ingested: see `reason` | No |
| `failed` | A dependency failed: see `reason` | Twice by Lambda, then the failure queue |

Rejection reasons: `unknown_bucket`, `unknown_route`, `invalid_object_path`, `unversioned_object`, `missing_sequencer`, `invalid_sequencer`, `unsupported_format`, `object_too_large`, `object_version_not_found`, `not_utf8_text`, `empty_document`, `too_many_chunks`, `metadata_invalid`. A rejected upload changes nothing: if an earlier revision of the key is published, it stays published.

### Deleted objects

The function is subscribed to `ObjectCreated` only. Deleting an object, or one of its versions, from the intake bucket **does not remove its chunks**: they stay retrievable, attributed to the version ID they were cut from. This is deliberate for a first version: a delete marker is easy to create by accident, and removal from the index should be a decision.

To remove an object from the index, an operator deletes the rows its recorded ingestion owns and its state row together, in one transaction, through the RDS Data API with the master secret's ARN (`begin-transaction`, two `execute-statement` calls with the transaction ID, `commit-transaction`):

```sql
DELETE FROM knowledge.chunks AS c
 USING knowledge.ingested_objects AS o
 WHERE o.bucket = '<intake bucket>'
   AND o.object_key = 'travel-platform/architecture/booking-confirmation.md'
   AND o.embedding_profile = 'cohere-embed-v4-1024'
   AND o.chunk_relation = 'knowledge.chunks'
   AND c.ingestion_id = o.ingestion_id
   AND c.initiative_id = o.initiative_id
   AND c.knowledge_source_id = o.knowledge_source_id
   AND c.embedding_profile = o.embedding_profile;

DELETE FROM knowledge.ingested_objects
 WHERE bucket = '<intake bucket>'
   AND object_key = 'travel-platform/architecture/booking-confirmation.md'
   AND embedding_profile = 'cohere-embed-v4-1024';
```

The first statement removes exactly the rows that object's current publication wrote, which is what the function itself would remove on the next revision. Do not delete by `document_id` or `path`: another object, or rows loaded by other means, can share them. Run the statements in this order, since the first reads the row the second removes.

Delete both: with the state row left behind, re-delivering the same version would be reported as a duplicate and write nothing. Uploading the object again afterwards ingests it as a new version. Keep noncurrent versions in the intake bucket for as long as their chunks are published, so a cited revision can still be read.

## Failures

One JSON line per record goes to the function's log group (`/aws/lambda/aidlc-<environment>-knowledge-ingestion`): `ingestion_id`, `initiative_id`, `knowledge_source_id`, `source_class`, `outcome`, `reason`, `chunk_count`, `object_bytes`, `object_key`, `object_version`, `request_id`, `build_id` and the stage timings `read_ms`, `chunk_ms`, `embed_ms`, `publish_ms`, `total_ms`. Document text, vectors and credentials are never logged, and errors are reported as codes, not as driver or SDK messages.

| Alarm | Means | Do |
| --- | --- | --- |
| `...-knowledge-ingestion-failed-events` | An event failed three times and is in the failure queue | Find the `failed` lines for the key and fix the cause from `reason` (`embedding_unavailable`, `embedding_failed`, `store_unavailable`, `store_credential_rejected`, `store_write_failed`, `object_read_denied`, `deadline_exceeded`). Then re-deliver: copy the object onto itself to create a new version, or invoke the function with the queued event. Both are safe to repeat. Purge the message. |
| `...-knowledge-ingestion-rejected-uploads` | An upload was rejected | Read `reason` and `object_key`. Fix the file or the key and upload again. Nothing was written. |

`store_credential_rejected` after a rotation means the secret and the role disagree: run `scripts/deploy/platform.sh database` again.

## Deploying to dev

Nothing below has been run. `plan` only reads; `apply`, `database` and `images` change the account and need the same authorization as any other change to it. See [staging deployment](staging-deployment.md) for the script and its safeguards.

```sh
export AIDLC_ENVIRONMENT=dev AIDLC_REGION=us-east-1
export AIDLC_ACCOUNT_ID=<12-digit account> AIDLC_STATE_BUCKET=<state bucket>
export AIDLC_SEED=$PWD/configs/deployments/dev.yaml
```

1. **Model access.** Enable Cohere Embed v4 for the account in `us-east-1` in the Bedrock console.
2. **Configure.** Append the settings in `infrastructure/terraform/platform/ingestion.dev.tfvars.example` to `infrastructure/terraform/platform/dev.tfvars`. The routes must match the dev seed, `configs/deployments/dev.yaml`: `travel-platform` with enabled knowledge sources `architecture` and `codebase`, both bound to `shared-vector`, and repository `travel-api`.
3. **Foundation plan.** Which command depends on what Terraform has deployed. Check with `terraform -chdir=infrastructure/terraform/platform output -raw build_id`.

   - **`dev` today: foundation only.** The dev foundation exists and the knowledge schema was applied, but no application build has been deployed, so `build_id` is `unknown` and there is no build SHA to name. Plan without a build argument:

     ```sh
     scripts/deploy/platform.sh init
     scripts/deploy/platform.sh plan
     ```

   - **An environment that already runs a build.** Name the deployed build, or the plan would remove the control plane and every agent: `scripts/deploy/platform.sh plan <deployed build SHA>`.

   Review the plan before applying. It must show **zero resources to destroy and none to replace**; `plan` prints anything it would destroy or replace, and `apply` refuses such a plan. Confirm in particular that the Aurora cluster and its instance, the VPC and endpoints, the KMS key, the existing buckets, the Cognito pool and the existing secret containers are unchanged or absent from the plan. The additions to expect are the intake bucket and its controls, the `ingestion` image repository, an empty writer secret, the ingestion security group and its rules on the database and endpoint groups, the function's role and policy, the failure queue, a log group, a metric filter and two alarms. There is no function yet. The only in-place changes that can appear are the `Purpose` tags of the console and artifact buckets and the observability stack's template, and only if the environment was applied before the foundation fixes in this change; an environment already applied with them shows neither. If anything else is changed, or anything is destroyed, stop and do not apply. Then `scripts/deploy/platform.sh apply`.
4. **Database.** `scripts/deploy/platform.sh database`, after step 3 has created the writer secret. It does four things: applies `infrastructure/database/knowledge.sql` and then `infrastructure/database/knowledge-ingestion.sql`, which is additive (a new state table and the writer role; `knowledge.chunks` and its rows and indexes are not altered); applies `infrastructure/database/knowledge-lexical.sql` and backfills existing chunks for BM25 search (see [hybrid retrieval](hybrid-retrieval.md); the command stops before changing any credential if the backfill cannot finish); sets a new password on `aidlc_ingest_writer` and stores it in the writer secret; and **rotates the reader credential**, setting a new password on `aidlc_reader` and storing it in the knowledge connection secret. Running agents pick the new reader password up on their next rejected connection. Run before step 3, the command still applies the migration but reports that ingestion is not configured and leaves the writer without a credential.
5. **Image.** After this change is on `develop`: `scripts/deploy/platform.sh images` from that commit. It builds and publishes the control-plane, agent and ingestion images and records all three digests in the build.
6. **Function.** `scripts/deploy/platform.sh plan <new build SHA>`, review, `apply`. Expect the ingestion function, its invoke configuration, the S3 permission and the bucket notification. On `dev` this is also the first application build, so the same plan creates the control plane and the five agent runtimes: a build record always carries all three image digests.

Rollback: plan and apply the previous build (on `dev`, where there is none, a plan without a build). A build published before this change has no ingestion digest, so that plan removes the function and the notification; `apply` refuses it unless `AIDLC_ALLOW_DESTROY=1`. Uploads made while the function is absent are not ingested later. The table, the role and the published chunks are unaffected.

## Verifying with the samples

Ingestion is verified with SQL: the uploads, the log lines and the rows below need nothing but this function. The browser Investigation test at the end is a separate step that also needs the agents' Cohere `search_query` embedder, which is not part of this change.

```sh
STACK=infrastructure/terraform/platform
BUCKET=$(terraform -chdir=$STACK output -json knowledge_ingestion | python3 -c 'import json,sys; print(json.load(sys.stdin)["intake_bucket"])')

aws s3 cp configs/ingestion/samples/architecture/booking-confirmation.md \
  "s3://$BUCKET/travel-platform/architecture/booking-confirmation.md"
aws s3 cp configs/ingestion/samples/codebase/confirmation_codes.py \
  "s3://$BUCKET/travel-platform/codebase/travel-api/src/travel_api/confirmation_codes.py"
```

Each upload should produce one log line with `"outcome":"published"` within a few seconds:

```sh
aws logs tail /aws/lambda/aidlc-dev-knowledge-ingestion --since 10m --format short
```

Check the rows and their attribution through the Data API (ARNs only; no credential is read):

```sh
DB=$(terraform -chdir=$STACK output -json knowledge_database)
arn() { echo "$DB" | python3 -c "import json,sys; print(json.load(sys.stdin)['$1'])"; }
aws rds-data execute-statement --resource-arn "$(arn cluster_arn)" --secret-arn "$(arn master_secret_arn)" \
  --database knowledge --format-records-as JSON --sql "
  SELECT knowledge_source_id, source_class, repository, document_id, path, revision, chunk_index,
         embedding_profile, vector_dims(embedding) AS dimensions, left(content, 60) AS starts_with
    FROM knowledge.chunks WHERE initiative_id = 'travel-platform'
     AND embedding_profile = 'cohere-embed-v4-1024' ORDER BY knowledge_source_id, path, chunk_index"
```

Expected: one row for `booking-confirmation.md` with `knowledge_source_id=architecture`, `source_class=design_document`, `document_id=booking-confirmation.md`, `repository` null (the sample fits in one chunk at the default size); one row for the code file with `knowledge_source_id=codebase`, `source_class=code`, `repository=travel-api`, `path=src/travel_api/confirmation_codes.py`; `dimensions` 1024 on both; and each `revision` equal to the version ID `aws s3api list-object-versions --bucket "$BUCKET" --prefix travel-platform/` shows as latest. `SELECT object_key, revision, chunk_count FROM knowledge.ingested_objects` shows the same two objects.

Upload the document again unchanged: a new version replaces the row (same content, new `revision`), still exactly one. Re-delivering an old event logs `duplicate` or `superseded` and changes nothing.

### Asking the Investigation agent

This step cannot pass yet. It needs the separate Cohere `search_query` change described under [Prerequisites](#prerequisites-and-open-items) to be merged and deployed with the agents; until then, stop after the SQL checks above. The sample document has one known answer.

Sign in to the dev console as a member of `travel-platform` with the `developer` role, create a workspace and ask for an investigation:

> How long is an unpaid booking held before it is released, and what releases it? Cite your source.

The answer should state **17 minutes** and the `hold-sweeper` job, and cite `booking-confirmation.md` from the `architecture` source at the revision you uploaded. A second question, "How many characters is a booking confirmation code and which letters does it never contain?", should answer eight characters and I, L, O, U, from the same document; the code sample in `codebase` agrees.

If the agent reports insufficient evidence, check in order: the rows exist under `cohere-embed-v4-1024`; the agents' `AIDLC_DEPLOY_EMBEDDING_PROFILE` is `cohere-embed-v4-1024`; the query embedder sends the Cohere `search_query` request.

## Prerequisites and open items

| | Item |
| --- | --- |
| **E2E dependency, met** | **Cohere query embedder.** A `cohere.embed-*` `embedding_model_id` now selects `CohereQueryEmbedder` (`src/ai_dlc/adapters/knowledge/cohere_query.py`), which sends `{"texts": [query], "input_type": "search_query", "embedding_types": ["float"], "output_dimension": 1024}` under profile `cohere-embed-v4-1024`; any other model keeps the Titan request. With the dev variables as they are, agents embed questions in the same space the function writes. Hybrid lexical and vector retrieval over the same rows is opt-in; see [hybrid retrieval](hybrid-retrieval.md). Neither has been exercised against the deployed model. |
| Prerequisite | Bedrock model access for Cohere Embed v4 in `us-east-1`. If the account reaches the model only through an inference profile, set `ingestion_embedding_model_id` to the profile ID and `ingestion_model_resource_arns` to the profile and model ARNs. Whether direct invocation of `cohere.embed-v4:0` is enabled in the dev account has not been checked. |
| Prerequisite | A Lambda concurrency quota of at least 14 in the account, or `ingestion_reserved_concurrency = -1`. Lambda refuses a reservation that leaves fewer than 10 unreserved executions, and a new account's quota can be 10. |
| Prerequisite | The dev seed defines the two routes' sources, bindings and repository (it does today, as `configs/deployments/staging.example.yaml` does). |
| Not verified | `terraform plan` against the dev state; a live invocation; the response shape Bedrock returns for `embedding_types: ["float"]` (the documentation shows both, so both are parsed); TLS to Aurora from the Lambda image (it trusts the Amazon RDS certificate bundle, as the agent image does). |
| Open | Deletion is manual (above). Uploads are whole files, so code revisions are S3 versions, not commits. Per-initiative isolation in a shared table is still a `WHERE` clause (threat T-37); the writer role can write any initiative's rows in the schema, bounded by the routes its configuration allows. |

## Local checks

```sh
pytest -q tests/test_knowledge_ingestion.py tests/test_ingestion_store.py tests/test_deployment_infrastructure.py

docker run -d --name aidlc-pgvector -e POSTGRES_PASSWORD=local-test-only -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16
AIDLC_TEST_POSTGRES_URL=postgresql://127.0.0.1:55432/postgres PGPASSWORD=local-test-only \
  pytest -q -rs tests/test_ingestion_store.py
```

The second run applies the checked-in SQL to a database that already holds a chunk, runs events through the handler into PostgreSQL as the real writer role, and reads the result back through the platform's pgvector retrieval adapter as the real reader role. Without the variable those tests are skipped. The CI job `knowledge-store` runs them on every pull request.

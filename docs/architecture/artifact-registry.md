# Artifact and evidence registry (AIDLC-63)

Artifacts are the durable outputs of work: designs, implementation results,
verification reports, analyses, diffs, reports. The registry gives each one an
immutable identity, an integrity digest, provenance, and typed links to the
artifacts it was built from.

- **Metadata**: DynamoDB operational table (`adapters/artifacts/dynamodb.py`).
- **Bodies**: S3, one immutable object per artifact (`adapters/artifacts/s3.py`).
- **Service**: `application/artifacts/service.py` (`ArtifactService`).

Knowledge storage (PostgreSQL + pgvector) is not involved. An artifact may later
be *ingested* as knowledge; that is a separate pipeline (see
[knowledge topology](knowledge-topology.md)).

## Record

`ArtifactRecord` carries: `artifact_id`, `initiative_id`, `workspace_id`,
optional `task_id`, `kind`, `title`, `media_type`, `sensitivity`
(`standard` | `restricted`), logical `store_id`, `sha256`, `size_bytes`,
`status`, `producer`, `model`, `evidence`, `predecessors`, execution `lineage`,
creator, timestamps and the pinned `initiative_revision`.

A record never contains a bucket, a prefix, a URL or the body.

### Provenance is three-valued

| Status | Meaning |
| --- | --- |
| `verified` | Observed by the platform itself. Today only one fact qualifies: the agent a durable step was dispatched to, read from the persisted execution record. |
| `reported` | Claimed by a caller or an agent. Stored as a claim. |
| `unavailable` | Nobody supplied it. |

The models make dishonest combinations unrepresentable: attribution without an
agent ID, or an agent ID marked `unavailable`, fails validation. A request has
no field that can set `verified`.

Model provenance is `unavailable` for step outputs: the platform does not
observe which model a remote agent used. Evidence citations returned by agents
are kept as `reported`.

## Access rule

Every read runs in this order, and stops at the first failure:

1. Membership of the requested initiative and the `artifact:read` permission,
   resolved from the authenticated principal. **No record or object is read
   before this.**
2. Metadata lookup by `(initiative_id, artifact_id)`.
3. Record rule: the artifact is `published`, its workspace is visible to the
   caller, and it is `standard` or the caller created it. Holders of
   `initiative:approval:manage` may read any artifact of the initiative; that
   use is an audited authorization decision.
4. For bodies only: the store binding is resolved through
   `ResourceBindingRegistry` with `READ` access, then the object is read and its
   digest verified.

Failing step 3 is reported as `artifact_not_found`, exactly like a missing ID.
Listings withhold restricted entries (a page may be shorter than its limit).
Lineage counts unreadable relatives in `withheld` and does not describe them.

Initiatives are isolated by key (`INIT#<initiative>#ART#<id>`), by binding
(one binding per environment and initiative; overlapping prefixes across
initiatives are rejected by the binding repository) and by object key.

## Publication protocol

```
authorize destination + resolve store binding (WRITE)
validate predecessors (published, same initiative, readable, typed)
1. DynamoDB  Put   META  status=pending           (attribute_not_exists)
2. S3        Put   <prefix>/<initiative>/<artifact>/<sha256>
                   IfNoneMatch=*, ChecksumSHA256
3. S3        Head  -> size and SHA-256 must equal the record
4. DynamoDB  Transact
     Put   META status=published   (status = pending AND sha256 = :digest)
     Check workspace exists
     Put   workspace link, task link            (attribute_not_exists)
     per predecessor: Check published, Put PRED edge, Put SUCC edge,
                      and Check APPROVAL exists for `implements`
```

No transaction spans S3 and DynamoDB, so the two failure windows are handled
explicitly:

| Failure | State left behind | Outcome |
| --- | --- | --- |
| Step 2 or 3 fails | `pending` metadata, no (or unverified) body | Never served or listed. `artifact.reconcile` abandons it after a 15 minute grace period. |
| Step 4 fails | `pending` metadata, verified body | Never served or listed. `artifact.reconcile` verifies the body and publishes it without rewriting. |
| Body later missing or altered | `published` metadata | `artifact.body` returns `artifact_body_unavailable`; bytes that fail the digest are not returned. |

Pending records are found through a sparse GSI1 partition. `abandoned` is
terminal. An abandoned artifact's body object, if any, is left for the bucket
lifecycle rule.

## Immutability

- The repository has no update or delete. `reserve` is create-only; `publish`
  and `abandon` require `status = pending`.
- The S3 key ends in the digest and is written with `IfNoneMatch=*`.
- Approval is a separate write-once item bound to the digest; the artifact
  record does not change when it is approved.

This is application-level immutability. Preventing an administrator or another
principal from altering objects or items requires IAM, S3 Versioning / Object
Lock and DynamoDB controls outside this code (see below).

## Lineage

`predecessors` are typed edges, stored in both directions (`PRED#`, `SUCC#`).

| Relation | New artifact | Predecessor |
| --- | --- | --- |
| `implements` | `implementation_result` | an **approved** `design` |
| `verifies` | `verification_report` | `implementation_result` |
| `derived_from`, `supersedes` | any | any |

Approval (`artifact.approve`) requires `initiative:approval:manage` and cannot
be given by the artifact's creator. `artifact.lineage` returns the ancestors
nearest first (bounded to 64) and the direct successors.

`artifact.publish_step_output` registers the persisted output of a succeeded
durable step. The body is the canonical JSON of the stored output; the ID is
derived from `(execution_id, step_id, kind)`, so repeating the call returns the
same artifact. `lineage` records execution, step, attempt, trace and remote
task IDs.

## Operations (`POST /invocations`)

`artifact.publish`, `artifact.publish_step_output`, `artifact.get`,
`artifact.body`, `artifact.lineage`, `artifact.approve`, `artifact.list`,
`artifact.list_task`, `artifact.reconcile`.

Inline bodies are limited to 4 MiB. Larger artifacts need a presigned-upload
flow, which is not implemented.

## Configuration and external requirements

`build_operational_state(..., bindings=<ResourceBindingRegistry>,
s3_client=<client>, artifact_buckets={"<bucket alias>": "<bucket name>"})`.

Tested here against in-process clients: adapter request shapes, conditions,
error handling and the protocol above. **Not** provisioned or verified by this
repository:

- the S3 bucket(s), with default encryption, Block Public Access, Versioning
  and, where retention demands it, Object Lock;
- a lifecycle rule for orphaned objects under abandoned artifacts;
- IAM: the runtime role needs `s3:PutObject`, `s3:GetObject` (and
  `s3:GetObjectAttributes` for checksums) on the bound prefixes only, and no
  `s3:DeleteObject`;
- registering one `ArtifactStoreBinding` per initiative and environment;
- conditional-write (`If-None-Match`) support on the target S3 endpoint;
- a scheduled caller for `artifact.reconcile`.

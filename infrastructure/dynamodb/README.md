# Operational state table

`operational-state-table.json` is generated from
`ai_dlc.adapters.dynamodb.schema.cloudformation_template()`:

```bash
python infrastructure/dynamodb/generate.py
```

It defines the single DynamoDB table described in
[the operational state model](../../docs/architecture/operational-state-model.md):
`pk`/`sk`, two all-attribute GSIs, on-demand billing, point-in-time recovery,
KMS encryption, deletion protection and TTL on `expires_at`.

Nothing in this repository deploys the stack. A test fails if the checked-in
file drifts from the generator. IAM policies, the KMS key policy, backups and
the audit-export pipeline are deployment-owned.

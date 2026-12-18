# Secrets and Credentials

Status: Implemented and tested over local doubles (AIDLC-85). Behaviour against AWS Secrets Manager and IAM is a staging check.

## Rules

1. No credential, database endpoint, access token or password is stored in source, Initiative Profiles, Resource Binding records, the seed, Terraform state, prompts or logs.
2. A Resource Binding names a **connection alias**. The alias is a lowercase name, never an endpoint, ARN or URL.
3. Only the adapter that opens a connection ever holds a secret value, and only for as long as the call.
4. A workload can read only the secrets of the binding types it was built to use, in its own environment.

## How an alias becomes a connection

```text
Resource Binding            connection_alias: shared-vector          (type: knowledge)
        |
ConnectionSecrets.resolve   aidlc/staging/connections/knowledge/shared-vector
        |                   <prefix>/<environment>/connections/<type>/<alias>
Secrets Manager             current version of that secret
        |
ConnectionSecret            opaque object; reveal("password") inside the adapter only
        |
pg8000 over TLS             the only code that sees host, user and password
```

The name is derived by `ai_dlc.application.secrets.SecretRef` from four values the caller of an agent cannot influence: the configured prefix, the deployment's environment, the binding's type, and the binding's alias. Terraform derives the same name (`storage.tf`), and a test keeps the two in step.

### Secret document

JSON with any of `username`, `password`, `host`, `port`, `dbname`, `token`, `client_id`, `client_secret`, `base_url`. The fields RDS adds (`engine`, `dbInstanceIdentifier`, `dbClusterIdentifier`) are ignored. Any other field makes the whole document invalid. An optional `allowed_initiatives` list restricts a dedicated connection to those initiatives. `allowed_hosts` lists the exact hosts the credential may be sent to; it is required for every connection that has a URL (Git, Jira, ServiceNow), and a secret without it is never sent anywhere ([connections](../architecture/connections.md#where-a-credential-may-be-sent)).

## Least privilege

| Layer | Restriction |
| --- | --- |
| Composition | `platform.secrets(*types)` builds a resolver limited to those binding types. The control plane is built with none. |
| IAM | Each agent role may read `secret:<prefix>/<environment>/connections/<type>/*` only for the types in `agent_secret_types`. The control-plane role has no Secrets Manager permission. |
| Secret | `allowed_initiatives` refuses resolution for any other initiative, even if a binding points at the alias. |
| Network | Secrets Manager is reached through a VPC endpoint whose security group admits only the agents. |
| Database | The stored credential is a role with `SELECT` on one schema and read-only transactions by default. |

## Rotation

- Values are cached for five minutes per process.
- If a connection is refused as bad credentials, the adapter re-reads the secret once. If the version changed it retries once with the new value; if not, it fails. There is no retry loop.
- A denied or missing secret is reported as `knowledge_unavailable` and nothing is cached.

To rotate the knowledge reader, run `scripts/deploy/platform.sh database` again. It sets a new password on the role and writes the new secret version. Agents in flight fail one connection and recover on the next. No deployment is needed.

Secrets for future external systems (Git, Jira, ServiceNow) are written by the owner of that system into the container Terraform created. Rotation there follows that system's process; the platform picks up the new version the same way.

## Failure behaviour

| Condition | Result | Seen by the caller |
| --- | --- | --- |
| Access denied (IAM or KMS) | `SecretAccessDeniedError` | Source reported unavailable; no evidence cited |
| Secret does not exist | `SecretNotFoundError` | Same |
| Service error or throttling | `SecretUnavailableError` | Same |
| Document malformed or has unknown fields | `SecretMalformedError` | Same |

Error messages never include the secret's name, the alias, or the SDK's message.

## Tests

`tests/security/test_secrets_management.py` covers name derivation, alias attacks, opacity (text, logs, pickle, JSON), malformed documents, per-workload and per-initiative restriction, environment separation, SDK error mapping, caching, rotation, denial, and a repository scan for secret-shaped values (access keys, private keys, tokens, RDS endpoints, connection strings, account-bound ARNs). `tests/test_deployment_composition.py::test_connection_details_reach_only_the_database_driver` shows that a full task run puts no credential, host name, alias or bearer token in results, prompts or logs.

## Not covered yet

- Git, Jira and ServiceNow credentials are read by the Gateway target functions (one secret type each) and, for validation, by the two validation functions ([connections](../architecture/connections.md#validation-is-a-separate-workload)). The control plane cannot read any connection secret in any configuration mode. An agent runtime reads `git-repository` secrets only if `agent_secret_types` grants it, to clone a workspace.
- Automatic rotation schedules (Secrets Manager rotation functions). Rotation is operator-run.
- Observed IAM denial in AWS. The denial path is tested against a double that raises the SDK's error.

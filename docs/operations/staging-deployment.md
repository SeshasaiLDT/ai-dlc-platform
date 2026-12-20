# Staging Deployment, Smoke Test and Rollback

Status: Written from the infrastructure code (AIDLC-88, AIDLC-91). **No step here has been run against an AWS account.** `terraform validate` passes and a read-only `terraform plan` succeeds (102 resources for the foundation, 117 with both images supplied). The first real run needs explicit authorization for the target account and environment, and will find things this guide could not.

Everything is driven by `scripts/deploy/platform.sh`. `plan`, `smoke` and `builds` only read. `apply`, `images` and `database` change the account and run only when you invoke them by name.

## Before you start

| Prerequisite | Detail |
| --- | --- |
| Authorization | Written approval to provision in the named account and region, and for the DNS change if a custom hostname is used. |
| Tools | Terraform 1.9 or newer (CI uses 1.17.3), AWS CLI v2, Docker with buildx, Python 3.12, Node 22 (for the console). |
| Credentials | A role in the target account that can create the resources in `infrastructure/terraform/platform`. Never the root user. |
| Region | One where Bedrock AgentCore Runtime, the chosen Bedrock models and Aurora PostgreSQL 16.8+ are available. |
| Bedrock model access | Enabled in the account for each model the seed names, and for `amazon.titan-embed-text-v2:0`. |
| State bucket | A private, versioned, encrypted S3 bucket for Terraform state. Created once, outside this stack. |
| Both repositories | `ai-dlc-platform` and `ai-dlc-ui`, each at a `develop` commit whose `gate` check passed. |

```sh
export AIDLC_ACCOUNT_ID=<12-digit account>      # never commit this
export AIDLC_REGION=<region>
export AIDLC_STATE_BUCKET=<state bucket name>
export AIDLC_ENVIRONMENT=staging                # the default
```

The script refuses to run if your credentials belong to a different account than `AIDLC_ACCOUNT_ID`.

## 1. Configure

```sh
cd ai-dlc-platform
cp infrastructure/terraform/platform/staging.tfvars.example infrastructure/terraform/platform/staging.tfvars
```

Fill in `staging.tfvars` (it is ignored by git): account, region, a unique `cognito_domain_prefix`, the Bedrock model ARNs the seed uses, and the connection aliases. Leave the build values commented out.

## 2. Foundation: repositories, network, data, identity

```sh
scripts/deploy/platform.sh init
scripts/deploy/platform.sh plan          # no build: foundation only
# read the plan
scripts/deploy/platform.sh apply         # type the environment name to confirm
```

This creates the VPC and endpoints, buckets, the DynamoDB table and alarms (through the existing CloudFormation templates), the Aurora cluster, empty secret containers, ECR repositories, the Cognito pool, API Gateway and CloudFront. It creates no function and no agent: those need images.

Aurora takes 10 to 15 minutes; CloudFront about five.

## 3. Users and the seed

Users exist only when an administrator creates them. Being able to sign in grants nothing: access comes from the seed.

```sh
POOL=$(terraform -chdir=infrastructure/terraform/platform output -raw user_pool_id)
aws cognito-idp admin-create-user --user-pool-id "$POOL" --username <email> \
  --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
aws cognito-idp list-users --user-pool-id "$POOL" --query 'Users[].{email:Attributes[?Name==`email`]|[0].Value,sub:Attributes[?Name==`sub`]|[0].Value}'
```

Copy `configs/deployments/staging.example.yaml` to `configs/deployments/staging.yaml` (ignored by git). Replace each `REPLACE-WITH-*` value: each user's `sub` value as a membership `subject_id`, and the Bedrock model identifiers. Validate it:

```sh
python -m ai_dlc.deployment.seed configs/deployments/staging.yaml > /dev/null && echo valid
export AIDLC_SEED=$PWD/configs/deployments/staging.yaml
```

## 4. Knowledge database

```sh
scripts/deploy/platform.sh database
```

Applies `infrastructure/database/knowledge.sql`, `infrastructure/database/knowledge-ingestion.sql` and `infrastructure/database/knowledge-lexical.sql` (the additive schema for BM25 search), in that order, through the RDS Data API. It then brings any existing chunks into the lexical corpus in batches and, only when none is pending, sets a generated password on the read-only role and stores it in Secrets Manager. Nothing is printed. Running it again rotates the credential. Lexical search is only used when `retrieval_mode = "hybrid"`; see [Hybrid knowledge retrieval](hybrid-retrieval.md).

When `ingestion_routes` is set, the command also stores the ingestion writer's credential. The table is empty afterwards: retrieval returns nothing and investigations report insufficient evidence until documents are ingested. See [knowledge ingestion](knowledge-ingestion.md).

## 5. Build and publish images

From a clean checkout of the `develop` commit you intend to deploy:

```sh
git checkout <full commit SHA on develop>
scripts/deploy/platform.sh images
```

Builds both images for linux/arm64, pushes them tagged with the commit SHA, and records the build (commit and both digests) in the configuration bucket. The script refuses a dirty tree or a commit that is not on `origin/develop`.

## 6. Deploy the build

```sh
scripts/deploy/platform.sh plan <full commit SHA>
# read the plan: five agent runtimes, the function, routes, the seed object
scripts/deploy/platform.sh apply
```

**Always name the build once one is deployed.** A plan made without a build describes the
foundation only, so on a running environment it would remove the control plane and every
agent. `plan` lists anything it would destroy or replace, and `apply` refuses such a plan
unless `AIDLC_ALLOW_DESTROY=1` is set (`allow_destroy` in the workflow).

## 7. Publish the console

In `ai-dlc-ui`, at the `develop` commit that pins a compatible platform revision (`.platform-revision`):

```sh
terraform -chdir=../ai-dlc-platform/infrastructure/terraform/platform output -json console_build_environment
export VITE_OIDC_AUTHORITY=... VITE_OIDC_CLIENT_ID=... VITE_OIDC_SCOPE="openid email profile" VITE_PLATFORM_URL=/invocations
export AIDLC_CONSOLE_BUCKET=$(terraform -chdir=../ai-dlc-platform/infrastructure/terraform/platform output -raw console_bucket)
export AIDLC_DISTRIBUTION_ID=$(terraform -chdir=../ai-dlc-platform/infrastructure/terraform/platform output -raw cloudfront_distribution_id)
scripts/publish-console.sh
```

## 8. DNS (only with a custom hostname)

Terraform outputs `cloudfront_domain_name`. The owner of the DNS zone creates the record for `hostname` pointing at it. This guide and the script never change DNS.

## 9. Smoke test

```sh
scripts/deploy/platform.sh smoke
```

Checks, read-only: the console is served; a client-side route falls back to the console; `/ping` answers through the same origin; an unauthenticated and a forged-token API call are refused with 401; security headers are present; all five agent runtimes report `READY`.

For the authenticated path, sign in to the console in a browser, then pass that session's access token (it is in the browser's session storage; do not save it anywhere):

```sh
AIDLC_SMOKE_TOKEN=<access token> scripts/deploy/platform.sh smoke
```

Then run the first end-to-end task by hand: sign in, open the initiative, create a workspace, ask for an investigation, and watch it reach a result. The browser suite for staging is described in the staging delivery guide of the `ai-dlc-ui` repository.

## Promotion

A build is promoted by identity. To move staging to a newer `develop` commit, repeat steps 5 to 7 with that commit. The deployed build is always visible:

```sh
scripts/deploy/platform.sh builds        # published builds, and which is deployed
```

Function descriptions, agent runtime descriptions and the `AIDLC_DEPLOY_BUILD_ID` variable all carry the commit SHA.

The same steps run from GitHub Actions (`Deploy staging`, manual): it refuses a commit that is not on `develop` or whose `gate` check did not pass, plans by default, and applies only with the environment name typed and the `staging` environment's reviewers approving.

## Rollback

Roll back to a build that was deployed before. Nothing is rebuilt: the images are still in ECR under their digests.

```sh
scripts/deploy/platform.sh builds
scripts/deploy/platform.sh plan <previous commit SHA>
# the plan should change only image references, descriptions and build identity
scripts/deploy/platform.sh apply
scripts/deploy/platform.sh smoke
```

Each agent runtime update creates a new AgentCore version from the previous image; the default endpoint follows it. The function is updated in place.

| What went wrong | Roll back |
| --- | --- |
| A bad platform build | The commands above. |
| A bad console build | In `ai-dlc-ui`, check out the previous commit and run `scripts/publish-console.sh` again. The bucket is versioned as a second line of defence. |
| A bad seed (someone lost or gained access) | Fix `staging.yaml`, `plan <deployed SHA>`, `apply`. Workloads read the seed at cold start; see the runbook for forcing a restart. |
| `apply` failed part-way | Fix the cause and run `plan` and `apply` again. Terraform continues from recorded state; do not delete resources by hand. |
| A schema change | `knowledge.sql` is additive and safe to re-run. There is no down-migration; restore from the cluster's automated backups if data was damaged. |

Rollback does not undo data written by the newer build. Operational records are forward-compatible by schema version; if a build wrote records an older build cannot read, restore the table to a point in time (enabled on the table) rather than deleting items.

## Removing the environment

`terraform destroy` is deliberately not scripted. The database and the user pool have deletion protection; buckets are versioned and non-empty. Tearing staging down is a decision for the platform owner and a manual, reviewed operation.

## Known gaps to expect on the first run

- Connection and model administration are off by default (`configuration_store = "seed"`). Turning them on, and enterprise tools (`enterprise_tools_enabled`), is in [connections-setup](connections-setup.md).

- The exact AgentCore invocation URL form for A2A, and whether `AGENTCORE_RUNTIME_URL` is set in the container, are taken from AWS documentation and not yet observed.
- Sign-out against Cognito may not redirect back: Cognito's logout endpoint is not standard OIDC end-session.
- AgentCore VPC mode supports specific availability zones per region; a subnet in an unsupported zone fails the runtime create. Adjust `availability_zone_count` or the zone list.
- Cold starts: the first request after idle may exceed API Gateway's 30-second limit while an agent container starts. The console retries reads; a first `task.resume` is unaffected because it is detached.

## Automatic dev code releases

Dev and staging use different GitHub environments and AWS roles. Dev releases run on
pushes to `develop` (and can be dispatched from `develop` again). They wait for the
successful `gate` and `test` checks for the exact merge commit. Older queued commits
are refused and the concurrency group serializes releases. Staging remains an
operator-triggered workflow.

The dev deployment workflow uses the existing image, plan, apply and smoke commands.
ECR's immutable commit tags permit reuse on a retry. Its AWS role refreshes the
existing foundation and only updates existing Lambda functions, AgentCore runtimes
and the seed. The Terraform plan is rejected if it creates, removes, replaces or
changes foundation resources. This keeps infrastructure provisioning and database
schema/credential rotation in the reviewed operator flow. In particular, enabling
new connections, networking, Gateway targets or IAM policies requires the operator
apply once before automatic application releases can succeed. The role cannot change
its own permissions. The plan itself is never saved to a public Actions artifact.

Before applying, configure the GitHub `dev` environment in each repository with a
custom deployment branch policy permitting only `develop`. Bootstrap the roles as
an AWS operator using `infrastructure/terraform/dev-cd` with the existing dev state
bucket and a **separate** state key `ai-dlc-platform/dev-cd/terraform.tfstate`. Set
`account_id`, `region`, `state_bucket`, `github_owner`, `github_owner_id` and
`github_repository_ids` (map with platform and ui keys) in the bootstrap stack.
Get the immutable IDs and subject prefix with `gh api repos/<owner>/<repo>` and
`gh api repos/<owner>/<repo>/actions/oidc/customization/sub`; the dev deployment
roles require the verified immutable repository subjects.
set `create_oidc_provider=false` if the GitHub Actions OIDC provider already exists.
This uses OIDC temporary credentials, with the audience and repository/environment
subject checked in the IAM trust. Restrict modifications to the develop branch to
trusted contributors. Keep the bootstrap stack outside the application workflow.

Configure these environment variables on the platform repo's `dev` environment:
`AWS_ACCOUNT_ID`, `AWS_REGION`, `TF_STATE_BUCKET`, `AWS_DEPLOY_ROLE_ARN` (platform
role). Set environment secrets `DEV_TFVARS` and `DEV_SEED` to the approved current
`dev.tfvars` and `dev.yaml` content, retaining the existing relative initiative file
paths. Update those secrets when the reviewed environment configuration changes.
Turn on the repository variable `DEV_DEPLOY_ENABLED=true` when ready. The workflow
is inert until that variable is set. After enabling it, rerun the latest develop push workflow (or dispatch it once
the workflow is present on the default branch).

A successful platform release writes `deployments/dev.json` to the existing private
configuration bucket, with its exact build SHA and status `ready`. The status is
written as `deploying` immediately before applying, and becomes ready only after
smoke checks succeed. A failed apply or smoke check leaves the marker non-ready.
Do not mark it ready by hand. Rerun the current release after correcting the issue.
The UI publisher uses the marker to wait until its platform revision pin is an
ancestor of a successfully deployed platform commit on `develop`.

The UI's separate OIDC role may read only that marker, upload the console assets
and invalidate its exact distribution. Configure `AWS_ACCOUNT_ID`, `AWS_REGION`,
`AWS_DEPLOY_ROLE_ARN`, `PLATFORM_MARKER_URI`, `CONSOLE_URL`, `CONSOLE_BUCKET`,
`DISTRIBUTION_ID`, `OIDC_AUTHORITY` and `OIDC_CLIENT_ID` in the UI `dev` environment
from the bootstrap/platform outputs. Enable its `DEV_DEPLOY_ENABLED` repo variable
once configured. It runs after its own successful CI and a compatible ready
platform marker, then verifies the public `build.json` after CloudFront invalidation.

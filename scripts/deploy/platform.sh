#!/usr/bin/env bash
# Deploy the AI-DLC platform to an AWS environment. See docs/operations/staging-deployment.md.
#
#   scripts/deploy/platform.sh <command> [arguments]
#
#   init                  initialise Terraform against the environment's state bucket
#   plan [build]          write a reviewable plan (tfplan) for a build; changes nothing
#   apply                 apply the plan written by `plan`; asks for typed confirmation
#   images                build both images from the checked-out develop commit and publish them
#   database              apply the knowledge schema and set the read-only role's credential
#   smoke                 read-only checks against the deployed environment
#   builds                list published builds (for promotion and rollback)
#
# Required environment: AIDLC_ACCOUNT_ID, AIDLC_REGION, AIDLC_STATE_BUCKET.
# Optional: AIDLC_ENVIRONMENT (default staging), AIDLC_TFVARS (default <stack>/<env>.tfvars).
#
# Nothing here prints or stores a credential. `plan`, `smoke` and `builds` only read. `apply`,
# `images` and `database` change the account and run only when invoked by name.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
STACK="$ROOT/infrastructure/terraform/platform"
ENVIRONMENT="${AIDLC_ENVIRONMENT:-staging}"
TFVARS="${AIDLC_TFVARS:-$STACK/$ENVIRONMENT.tfvars}"
PLAN="$STACK/$ENVIRONMENT.tfplan"

die() { echo "error: $*" >&2; exit 1; }
need() { [ -n "${!1:-}" ] || die "$1 is not set"; }

context() {
  need AIDLC_ACCOUNT_ID; need AIDLC_REGION; need AIDLC_STATE_BUCKET
  export AWS_REGION="$AIDLC_REGION" AWS_DEFAULT_REGION="$AIDLC_REGION"
  local actual
  actual="$(aws sts get-caller-identity --query Account --output text)"
  [ "$actual" = "$AIDLC_ACCOUNT_ID" ] || die "credentials are for a different account than AIDLC_ACCOUNT_ID"
  export TF_VAR_account_id="$AIDLC_ACCOUNT_ID" TF_VAR_region="$AIDLC_REGION" TF_VAR_environment="$ENVIRONMENT"
}

tf() { terraform -chdir="$STACK" "$@"; }
output() { tf output -json "$1"; }
build_record() { echo "s3://$(tf output -raw seed_uri | sed -E 's#^s3://([^/]+)/.*#\1#')/builds/$1.json"; }

cmd_init() {
  context
  tf init -input=false \
    -backend-config="bucket=$AIDLC_STATE_BUCKET" \
    -backend-config="key=ai-dlc-platform/$ENVIRONMENT/terraform.tfstate" \
    -backend-config="region=$AIDLC_REGION" \
    -backend-config="encrypt=true" \
    -backend-config="use_lockfile=true"
}

# A build is a develop commit plus the two image digests published from it.
cmd_plan() {
  context
  [ -f "$TFVARS" ] || die "missing $TFVARS (copy staging.tfvars.example)"
  local build="${1:-}" args=(-input=false -var-file="$TFVARS" -out="$PLAN")
  if [ -n "$build" ]; then
    local record="$STACK/.build-$build.json"
    aws s3 cp --quiet "$(build_record "$build")" "$record" || die "no published build $build"
    args+=(-var-file="$record")
    local seed="$STACK/.seed-$ENVIRONMENT.json"
    [ -n "${AIDLC_SEED:-}" ] || die "AIDLC_SEED must name the seed YAML for $ENVIRONMENT"
    PYTHONPATH="$ROOT/src" python3 -m ai_dlc.deployment.seed "$AIDLC_SEED" > "$seed"
    args+=(-var="seed_file=$seed")
  else
    echo "No build given: planning the foundation only (repositories, network, data, identity)."
  fi
  tf plan "${args[@]}"
  echo
  echo "Plan written to $PLAN. Review it, then run: scripts/deploy/platform.sh apply"
}

cmd_apply() {
  context
  [ -f "$PLAN" ] || die "no plan to apply; run plan first"
  echo "About to change AWS account $AIDLC_ACCOUNT_ID, region $AIDLC_REGION, environment $ENVIRONMENT."
  read -r -p "Type the environment name to apply the reviewed plan: " answer
  [ "$answer" = "$ENVIRONMENT" ] || die "not confirmed"
  tf apply -input=false "$PLAN"
  rm -f "$PLAN"
}

cmd_images() {
  context
  cd "$ROOT"
  git fetch --quiet origin develop
  [ -z "$(git status --porcelain)" ] || die "working tree is not clean; builds come from a commit"
  local sha; sha="$(git rev-parse HEAD)"
  git merge-base --is-ancestor "$sha" origin/develop || die "$sha is not on origin/develop"

  local registry repositories control agent
  repositories="$(output image_repositories)"
  control="$(echo "$repositories" | python3 -c 'import json,sys; print(json.load(sys.stdin)["control-plane"])')"
  agent="$(echo "$repositories" | python3 -c 'import json,sys; print(json.load(sys.stdin)["agent"])')"
  registry="${control%%/*}"
  aws ecr get-login-password | docker login --username AWS --password-stdin "$registry" >/dev/null

  docker buildx build --platform linux/arm64 --provenance=false --build-arg "BUILD_ID=$sha" \
    -f infrastructure/images/control-plane.Dockerfile -t "$control:$sha" --push .
  docker buildx build --platform linux/arm64 --provenance=false --build-arg "BUILD_ID=$sha" \
    -f infrastructure/images/agent.Dockerfile -t "$agent:$sha" --push .

  digest() { aws ecr describe-images --repository-name "${1#*/}" --image-ids "imageTag=$sha" \
    --query 'imageDetails[0].imageDigest' --output text; }
  local record; record="$(mktemp)"
  python3 - "$sha" "$(digest "$control")" "$(digest "$agent")" > "$record" <<'PY'
import json, sys
sha, control, agent = sys.argv[1:]
print(json.dumps({"build_id": sha, "control_plane_image_digest": control, "agent_image_digest": agent}))
PY
  aws s3 cp --quiet "$record" "$(build_record "$sha")"
  rm -f "$record"
  echo "Published build $sha. Next: scripts/deploy/platform.sh plan $sha"
}

cmd_builds() {
  context
  aws s3 ls "$(build_record x | sed 's#x.json$##')" | awk '{print $1, $2, $4}' | sed 's/\.json$//'
  echo "deployed: $(tf output -raw build_id)"
}

# Runs SQL through the RDS Data API, authenticated by the master secret's ARN: no network path
# into the VPC and no credential on this machine. The reader's password is generated here,
# set on the role, written to Secrets Manager, and never echoed.
cmd_database() {
  context
  local info cluster master database
  info="$(output knowledge_database)"
  field() { echo "$info" | python3 -c "import json,sys; v=json.load(sys.stdin)[\"$1\"]; print(v if isinstance(v,str) else '\n'.join(v))"; }
  cluster="$(field cluster_arn)"; master="$(field master_secret_arn)"; database="$(field database)"
  run_sql() { aws rds-data execute-statement --resource-arn "$cluster" --secret-arn "$master" \
    --database "$database" --sql "$1" >/dev/null; }

  python3 - "$ROOT/infrastructure/database/knowledge.sql" <<'PY' | while IFS= read -r -d '' statement; do run_sql "$statement"; done
import sys
for statement in open(sys.argv[1]).read().split("\n--;\n"):
    lines = [line for line in statement.splitlines() if not line.startswith("--")]
    if "".join(lines).strip():
        sys.stdout.write("\n".join(lines).strip() + "\0")
PY
  echo "Schema applied."

  local host password
  host="$(aws rds describe-db-clusters --db-cluster-identifier "$cluster" \
    --query 'DBClusters[0].Endpoint' --output text)"
  password="$(openssl rand -base64 36 | tr -d '/+=\n' | cut -c1-40)"
  run_sql "ALTER ROLE aidlc_reader PASSWORD '$password'"
  field reader_secret_ids | while IFS= read -r secret; do
    [ -n "$secret" ] || continue
    aws secretsmanager put-secret-value --secret-id "$secret" --secret-string "$(
      python3 -c 'import json,sys; print(json.dumps({"username":"aidlc_reader","password":sys.argv[1],"host":sys.argv[2],"port":5432,"dbname":sys.argv[3]}))' \
        "$password" "$host" "$database"
    )" >/dev/null
    echo "Reader credential stored under $secret."
  done
  unset password
  echo "Running this command again rotates the reader credential; agents pick it up on the next rejected connection."
}

cmd_smoke() {
  context
  local url failures=0
  url="$(tf output -raw console_url)"
  check() {  # description, expected, actual
    if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1 (expected $2, got $3)"; failures=$((failures + 1)); fi
  }
  check "console is served" 200 "$(curl -s -o /dev/null -w '%{http_code}' "$url/")"
  check "client-side route falls back to the console" 200 "$(curl -s -o /dev/null -w '%{http_code}' "$url/signin")"
  check "platform health through the same origin" '{"status": "Healthy"}' "$(curl -s "$url/ping")"
  check "an unauthenticated API call is refused" 401 "$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    -H 'content-type: application/json' -d '{"operation":"initiative.list","request":{}}' "$url/invocations")"
  check "a forged token is refused" 401 "$(curl -s -o /dev/null -w '%{http_code}' -X POST \
    -H 'content-type: application/json' -H 'authorization: Bearer not.a.token' \
    -d '{"operation":"initiative.list","request":{}}' "$url/invocations")"
  check "security headers are set" 1 "$(curl -sI "$url/" | grep -ci '^content-security-policy:')"

  local capability runtime status
  while read -r capability runtime; do
    status="$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$runtime" --query status --output text)"
    check "agent $capability is READY" READY "$status"
  done < <(output agent_runtimes | python3 -c 'import json,sys; [print(k, v["id"]) for k, v in json.load(sys.stdin).items()]')

  # With a signed-in user's token (never stored): the authenticated path end to end.
  if [ -n "${AIDLC_SMOKE_TOKEN:-}" ]; then
    check "a member can list their initiatives" 200 "$(curl -s -o /dev/null -w '%{http_code}' -X POST \
      -H 'content-type: application/json' -H "authorization: Bearer $AIDLC_SMOKE_TOKEN" \
      -d '{"operation":"initiative.list","request":{}}' "$url/invocations")"
  else
    echo "skip  authenticated call (set AIDLC_SMOKE_TOKEN to a signed-in user's access token)"
  fi
  [ "$failures" -eq 0 ] || die "$failures smoke check(s) failed"
  echo "Smoke checks passed for build $(tf output -raw build_id)."
}

command="${1:-}"; shift || true
case "$command" in
  init|plan|apply|images|database|smoke|builds) "cmd_$command" "$@" ;;
  *) sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

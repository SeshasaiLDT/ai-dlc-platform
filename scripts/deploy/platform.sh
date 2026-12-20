#!/usr/bin/env bash
# Deploy the AI-DLC platform to an AWS environment. See docs/operations/staging-deployment.md.
#
#   scripts/deploy/platform.sh <command> [arguments]
#
#   init                  initialise Terraform against the environment's state bucket
#   plan [build]          write a reviewable plan (tfplan) for a build; changes nothing
#   apply                 apply the plan written by `plan`; asks for typed confirmation
#   images                build the images from the checked-out develop commit and publish them
#   database              apply the knowledge schema (vector search, ingestion and lexical
#                         search), backfill the lexical columns, and set the reader and
#                         writer credentials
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

# A build is a develop commit plus the image digests published from it.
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
  local removed; removed="$(destroyed)"
  if [ -n "$removed" ]; then
    echo "This plan DESTROYS or REPLACES:"; echo "$removed" | sed 's/^/  /'
    echo "apply will refuse it unless AIDLC_ALLOW_DESTROY=1 is set."
    echo
  fi
  echo "Plan written to $PLAN. Review it, then run: scripts/deploy/platform.sh apply"
}

# Addresses the saved plan deletes or replaces. Planning without a build on an environment that
# already runs one would remove the control plane and every agent; nothing destructive is
# applied unless the operator says so.
destroyed() {
  tf show -json "$PLAN" | python3 -c '
import json, sys
for change in json.load(sys.stdin).get("resource_changes", []):
    if "delete" in change["change"]["actions"]:
        print(change["address"])'
}

cmd_apply() {
  context
  [ -f "$PLAN" ] || die "no plan to apply; run plan first"
  local removed; removed="$(destroyed)"
  if [ -n "$removed" ] && [ "${AIDLC_ALLOW_DESTROY:-}" != "1" ]; then
    echo "$removed" | sed 's/^/  /' >&2
    die "the plan destroys or replaces the resources above; set AIDLC_ALLOW_DESTROY=1 to apply it"
  fi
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

  local registry repositories control agent ingestion
  repositories="$(output image_repositories)"
  control="$(echo "$repositories" | python3 -c 'import json,sys; print(json.load(sys.stdin)["control-plane"])')"
  agent="$(echo "$repositories" | python3 -c 'import json,sys; print(json.load(sys.stdin)["agent"])')"
  # Empty until the foundation has been applied with this repository in it.
  ingestion="$(echo "$repositories" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("ingestion", ""))')"
  registry="${control%%/*}"
  aws ecr get-login-password | docker login --username AWS --password-stdin "$registry" >/dev/null

  # Immutable commit tags let a failed/retried release reuse images already published.
  build_image() {
    local repository="$1" dockerfile="$2" result
    if result="$(aws ecr describe-images --repository-name "${repository#*/}" \
      --image-ids "imageTag=$sha" --query 'imageDetails[0].imageDigest' --output text 2>&1)"; then
      [[ "$result" =~ ^sha256:[0-9a-f]{64}$ ]] || die "invalid image digest for $sha"
      echo "Reusing immutable image for $sha in ${repository#*/}"
      return
    fi
    [[ "$result" == *ImageNotFoundException* ]] || die "could not check existing image"
    docker buildx build --platform linux/arm64 --provenance=false --build-arg "BUILD_ID=$sha" \
      -f "$dockerfile" -t "$repository:$sha" --push .
  }
  build_image "$control" infrastructure/images/control-plane.Dockerfile
  build_image "$agent" infrastructure/images/agent.Dockerfile
  if [ -n "$ingestion" ]; then
    build_image "$ingestion" infrastructure/images/ingestion.Dockerfile
  fi

  digest() { aws ecr describe-images --repository-name "${1#*/}" --image-ids "imageTag=$sha" \
    --query 'imageDetails[0].imageDigest' --output text; }
  local record ingestion_digest=""; record="$(mktemp)"
  [ -z "$ingestion" ] || ingestion_digest="$(digest "$ingestion")"
  python3 - "$sha" "$(digest "$control")" "$(digest "$agent")" "$ingestion_digest" > "$record" <<'PY'
import json, sys
sha, control, agent, ingestion = sys.argv[1:]
build = {"build_id": sha, "control_plane_image_digest": control, "agent_image_digest": agent}
if ingestion:
    build["ingestion_image_digest"] = ingestion
print(json.dumps(build))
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
# Brings the chunks stored before lexical search existed into its corpus, 500 per statement,
# and returns only when none is left. $1 names a function that runs one SQL statement and
# prints the integer it returns.
#
# knowledge.lexical_backfill skips rows another transaction has locked, so a batch that changes
# nothing does not mean nothing is left: an ingestion replacing those rows produces the same 0.
# Only the count of pending rows ends the loop. While rows remain and a batch changes none of
# them, the wait doubles from AIDLC_BACKFILL_WAIT_SECONDS (2) up to a minute; after
# AIDLC_BACKFILL_ATTEMPTS (6) such batches in a row the command fails, about a minute in all.
lexical_backfill() {
  local number="$1" changed pending total=0 batches=0 idle=0
  local attempts="${AIDLC_BACKFILL_ATTEMPTS:-6}" first="${AIDLC_BACKFILL_WAIT_SECONDS:-2}" delay
  delay="$first"
  while :; do
    changed="$("$number" 'SELECT knowledge.lexical_backfill(500)')"
    case "$changed" in ''|*[!0-9]*) die "the lexical backfill returned no count; no credential was changed. Run this command again." ;; esac
    if [ "$changed" -gt 0 ]; then
      total=$((total + changed)); batches=$((batches + 1)); idle=0; delay="$first"
      [ "$batches" -lt 20000 ] || die "the lexical backfill did not finish after $total chunks; no credential was changed. Run this command again."
      continue
    fi
    pending="$("$number" 'SELECT count(*) FROM knowledge.chunks WHERE lexical_tf IS NULL')"
    case "$pending" in ''|*[!0-9]*) die "the pending lexical count could not be read; no credential was changed. Run this command again." ;; esac
    if [ "$pending" -eq 0 ]; then
      echo "Lexical backfill complete: $total chunks updated, 0 pending."
      return 0
    fi
    idle=$((idle + 1))
    [ "$idle" -lt "$attempts" ] || die "the lexical backfill is incomplete: $pending chunks are still pending, locked by another transaction (an ingestion in progress?), after $total were updated. No credential was changed. Run this command again when that transaction has finished."
    echo "Lexical backfill: $pending chunks pending but locked by another transaction; retrying in ${delay}s ($idle of $attempts)." >&2
    sleep "$delay"
    delay=$((delay * 2)); [ "$delay" -le 60 ] || delay=60
  done
}

cmd_database() {
  context
  local info cluster master database
  info="$(output knowledge_database)"
  field() { echo "$info" | python3 -c "import json,sys; v=json.load(sys.stdin)[\"$1\"]; print(v if isinstance(v,str) else '\n'.join(v))"; }
  cluster="$(field cluster_arn)"; master="$(field master_secret_arn)"; database="$(field database)"
  run_sql() { aws rds-data execute-statement --resource-arn "$cluster" --secret-arn "$master" \
    --database "$database" --sql "$1" >/dev/null; }

  local schema
  for schema in knowledge.sql knowledge-ingestion.sql knowledge-lexical.sql; do
  python3 - "$ROOT/infrastructure/database/$schema" <<'PY' | while IFS= read -r -d '' statement; do run_sql "$statement"; done
import sys
for statement in open(sys.argv[1]).read().split("\n--;\n"):
    lines = [line for line in statement.splitlines() if not line.startswith("--")]
    if "".join(lines).strip():
        sys.stdout.write("\n".join(lines).strip() + "\0")
PY
  done
  echo "Schema applied."

  # Every existing chunk joins the lexical corpus before any credential below is changed. If
  # the backfill cannot finish, the command stops here and nothing has been rotated.
  number() { aws rds-data execute-statement --resource-arn "$cluster" --secret-arn "$master" \
    --database "$database" --sql "$1" --query 'records[0][0].longValue' --output text; }
  lexical_backfill number

  local host
  host="$(aws rds describe-db-clusters --db-cluster-identifier "$cluster" \
    --query 'DBClusters[0].Endpoint' --output text)"
  # The credential goes through files only this user can read, never a command line.
  local scratch; scratch="$(umask 077 && mktemp -d)"
  # shellcheck disable=SC2064  # expand now: the variable is local to this function
  trap "rm -rf '$scratch'" EXIT

  # set_credential <role>: a new password for the role, stored under each secret ID on stdin.
  set_credential() {
  local role="$1" password secret
  password="$(openssl rand -base64 36 | tr -d '/+=\n' | cut -c1-40)"
  (umask 077 && printf "ALTER ROLE %s PASSWORD '%s'" "$role" "$password" > "$scratch/alter.sql")
  aws rds-data execute-statement --resource-arn "$cluster" --secret-arn "$master" \
    --database "$database" --sql "file://$scratch/alter.sql" >/dev/null
  while IFS= read -r secret; do
    [ -n "$secret" ] || continue
    # Keep what an operator added to the document (for example allowed_initiatives); replace
    # only the connection fields. A container with no value yet starts empty.
    { aws secretsmanager get-secret-value --secret-id "$secret" --query SecretString \
        --output text 2>/dev/null || echo '{}'; } |
      (umask 077 && AIDLC_READER_PASSWORD="$password" python3 -c '
import json, os, sys
try:
    document = json.loads(sys.stdin.read())
except ValueError:
    document = {}
if not isinstance(document, dict):
    document = {}
document.update(username=sys.argv[4], password=os.environ["AIDLC_READER_PASSWORD"],
                host=sys.argv[1], port=5432, dbname=sys.argv[2])
json.dump(document, open(sys.argv[3], "w"))' "$host" "$database" "$scratch/secret.json" "$role")
    aws secretsmanager put-secret-value --secret-id "$secret" \
      --secret-string "file://$scratch/secret.json" >/dev/null ||
      die "the password of $role was changed in the database but not stored under $secret; run this command again"
    echo "Credential of $role stored under $secret."
  done
  rm -f "$scratch/alter.sql" "$scratch/secret.json"
  }

  set_credential aidlc_reader < <(field reader_secret_ids)
  # Present only when ingestion is configured (ingestion_routes); the role exists either way.
  local writer
  writer="$(echo "$info" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("writer_secret_id") or "")')"
  if [ -n "$writer" ]; then
    set_credential aidlc_ingest_writer <<< "$writer"
  else
    echo "Ingestion is not configured: the writer role has no credential and cannot log in."
  fi
  rm -rf "$scratch"
  echo "Running this command again rotates these credentials; workloads pick them up on the next rejected connection."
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
  # API Gateway may answer its own reserved /ping with Healthy Connection. Check the
  # edge separately and invoke the actual deployed Lambda's /ping to verify the app.
  check "platform health through the same origin" 200 "$(curl -s --max-time 30 -o /dev/null -w '%{http_code}' "$url/ping")"
  local health_file function health_status
  health_file="$(mktemp)"
  function="$(tf output -raw control_plane_function)"
  if aws lambda invoke --function-name "$function" --cli-binary-format raw-in-base64-out \
    --payload '{"version":"2.0","rawPath":"/ping","requestContext":{"http":{"method":"GET","path":"/ping"}},"headers":{}}' \
    "$health_file" >/dev/null; then
    health_status="$(python3 -c 'import json, sys; r=json.load(open(sys.argv[1])); print("Healthy" if r.get("statusCode") == 200 and json.loads(r.get("body", "{}")) == {"status": "Healthy"} else "failed")' "$health_file")"
    check "control plane Lambda is healthy" Healthy "$health_status"
  else
    check "control plane Lambda is healthy" Healthy failed
  fi
  rm -f "$health_file"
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

# Sourced rather than run (the tests do this to call one function): define and stop.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then return 0; fi

command="${1:-}"; shift || true
case "$command" in
  init|plan|apply|images|database|smoke|builds) "cmd_$command" "$@" ;;
  *) sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

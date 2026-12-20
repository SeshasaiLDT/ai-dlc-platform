#!/usr/bin/env bash
# Publish a code release to the existing dev foundation. Infra changes are planned but
# require the existing operator-reviewed Terraform flow and its infrastructure permissions.
set -euo pipefail
: "${BUILD:?build SHA required}" "${AIDLC_SEED:?dev seed required}"
[[ "$BUILD" =~ ^[0-9a-f]{40}$ ]]
[ "${AIDLC_ENVIRONMENT:-}" = dev ]
[ "$BUILD" = "$(git rev-parse HEAD)" ]
stack=infrastructure/terraform/platform
scripts/deploy/platform.sh init
scripts/deploy/platform.sh images
# Never expose the full Terraform plan from a public Actions job.
plan_log="$(mktemp)"
trap 'rm -f "$plan_log"' EXIT
if ! scripts/deploy/platform.sh plan "$BUILD" > "$plan_log" 2>&1; then
  # Safe diagnostics: action names only, never resource identifiers or the plan text.
  grep -Eo 'not authorized to perform: [[:alnum:]_-]+:[[:alnum:]_*-]+' "$plan_log" | sort -u >&2 || true
  echo 'Terraform plan failed. Reproduce with the dev configuration and inspect locally.' >&2
  exit 1
fi
grep -E '^(Plan:|No changes|This plan DESTROYS|  aws_[a-z_]+\.)' "$plan_log" || true
terraform -chdir="$stack" show -json dev.tfplan | python3 scripts/deploy/validate-dev-plan.py
# Serialize deployments, and never release an older queued commit after a newer merge.
git fetch --quiet origin develop
[ "$BUILD" = "$(git rev-parse origin/develop)" ]
seed_uri="$(terraform -chdir="$stack" output -raw seed_uri)"
marker="${seed_uri%/seed/dev.json}/deployments/dev.json"
write_status() {
  printf '{"build_id":"%s","status":"%s"}\n' "$BUILD" "$1" | \
    aws s3 cp - "$marker" --content-type application/json --only-show-errors
}
write_status deploying
printf 'dev\n' | scripts/deploy/platform.sh apply
scripts/deploy/platform.sh smoke
[ "$(terraform -chdir="$stack" output -raw build_id)" = "$BUILD" ]
write_status ready

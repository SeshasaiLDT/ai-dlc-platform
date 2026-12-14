#!/usr/bin/env bash
# Start both images with placeholder configuration and no AWS access, and check the hosting
# contracts: AgentCore A2A for the agent (ping, public card, authenticated endpoint) and the
# Lambda runtime interface for the control plane and, when given, the ingestion function.
# No request here reaches an AWS service.
#
#   scripts/ci/image-smoke.sh <agent-image> <control-plane-image> [ingestion-image]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
AGENT_IMAGE="$1"; CONTROL_IMAGE="$2"; INGESTION_IMAGE="${3:-}"
WORK="$(mktemp -d)"; chmod 755 "$WORK"
trap 'docker rm -f aidlc-smoke-agent aidlc-smoke-control aidlc-smoke-ingestion >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT

# Rendered by the image itself, so the host needs no Python packages.
docker run --rm -v "$ROOT/configs:/configs:ro" "$AGENT_IMAGE" \
  python -m ai_dlc.deployment.seed /configs/deployments/staging.example.yaml > "$WORK/seed.json"
chmod 644 "$WORK/seed.json"
cat > "$WORK/common.env" <<'ENV'
AIDLC_DEPLOY_ENVIRONMENT=staging
AIDLC_DEPLOY_REGION=us-east-1
AIDLC_DEPLOY_TABLE_NAME=placeholder-table
AIDLC_DEPLOY_PAYLOAD_BUCKET=placeholder-bucket
AIDLC_DEPLOY_OIDC_ISSUER=https://idp.invalid
AIDLC_DEPLOY_OIDC_JWKS_URI=https://idp.invalid/jwks.json
AIDLC_DEPLOY_OIDC_AUDIENCES=placeholder-client
AIDLC_DEPLOY_SEED_URI=/seed/seed.json
AWS_ACCESS_KEY_ID=placeholder
AWS_SECRET_ACCESS_KEY=placeholder
AWS_EC2_METADATA_DISABLED=true
ENV
cat > "$WORK/agent.env" <<'ENV'
AIDLC_CAPABILITY_CAPABILITY=investigation
AIDLC_CAPABILITY_DEPENDENCIES=ai_dlc.deployment.agents:dependencies
AIDLC_CAPABILITY_RESOURCE_ENVIRONMENT=staging
AIDLC_CAPABILITY_BIND_HOST=0.0.0.0
AIDLC_CAPABILITY_BIND_PORT=9000
AIDLC_CAPABILITY_ENDPOINT_PATH=/
AIDLC_DEPLOY_EMBEDDING_MODEL_ID=amazon.titan-embed-text-v2:0
ENV
printf 'AIDLC_DEPLOY_AGENT_ENDPOINTS={"investigation":"https://agent.invalid/"}\n' > "$WORK/control.env"

docker run -d --name aidlc-smoke-agent -p 127.0.0.1:19000:9000 \
  --env-file "$WORK/common.env" --env-file "$WORK/agent.env" -v "$WORK:/seed:ro" "$AGENT_IMAGE" >/dev/null
docker run -d --name aidlc-smoke-control -p 127.0.0.1:19001:8080 \
  --env-file "$WORK/common.env" --env-file "$WORK/control.env" -v "$WORK:/seed:ro" "$CONTROL_IMAGE" >/dev/null

if [ -n "$INGESTION_IMAGE" ]; then
  cat > "$WORK/ingestion.env" <<'ENV'
AIDLC_INGEST_ENVIRONMENT=staging
AIDLC_INGEST_REGION=us-east-1
AIDLC_INGEST_INTAKE_BUCKET=placeholder-intake
AIDLC_INGEST_ROUTES=[{"prefix":"travel-platform/architecture/","initiative_id":"travel-platform","knowledge_source_id":"architecture","source_class":"design_document"}]
AIDLC_INGEST_SEED_URI=/seed/seed.json
AIDLC_INGEST_CONNECTION_ALIAS=shared-vector
AWS_ACCESS_KEY_ID=placeholder
AWS_SECRET_ACCESS_KEY=placeholder
AWS_EC2_METADATA_DISABLED=true
ENV
  docker run -d --name aidlc-smoke-ingestion -p 127.0.0.1:19002:8080 \
    --env-file "$WORK/ingestion.env" -v "$WORK:/seed:ro" "$INGESTION_IMAGE" >/dev/null
fi

for _ in $(seq 1 30); do
  curl -sf -m 2 http://127.0.0.1:19000/ping >/dev/null 2>&1 && break
  sleep 1
done

failures=0
check() {
  if [ "$2" = "$3" ]; then echo "ok    $1"; else echo "FAIL  $1 (expected $2, got $3)"; failures=$((failures + 1)); fi
}
invoke() { curl -s -m 30 -X POST http://127.0.0.1:19001/2015-03-31/functions/function/invocations -d "$1"; }
status_of() { python3 -c 'import json,sys; print(json.load(sys.stdin).get("statusCode"))'; }

check "agent answers ping" '{"status": "Healthy"}' "$(curl -s -m 5 http://127.0.0.1:19000/ping)"
check "agent serves its card" 200 "$(curl -s -m 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:19000/.well-known/agent-card.json)"
check "agent refuses an unauthenticated call" 401 "$(curl -s -m 5 -o /dev/null -w '%{http_code}' -X POST -d '{}' http://127.0.0.1:19000/)"
check "agent does not run as root" 65532 "$(docker exec aidlc-smoke-agent id -u)"
check "control plane answers ping" 200 "$(invoke '{"version":"2.0","rawPath":"/ping","requestContext":{"http":{"method":"GET","path":"/ping"}},"headers":{}}' | status_of)"
check "control plane refuses an unauthenticated call" 401 "$(invoke '{"version":"2.0","rawPath":"/invocations","requestContext":{"http":{"method":"POST","path":"/invocations"}},"headers":{"content-type":"application/json"},"body":"{\"operation\":\"initiative.list\",\"request\":{}}"}' | status_of)"

if [ -n "$INGESTION_IMAGE" ]; then
  ingest() { curl -s -m 30 -X POST http://127.0.0.1:19002/2015-03-31/functions/function/invocations -d "$1"; }
  # Composition (configuration, routes against the seed) happens on the first event. Neither
  # event reaches S3, Bedrock or the database: one is empty and one is refused by its route.
  check "ingestion starts and accepts an empty event" '{"records": 0, "outcomes": {}}' "$(ingest '{"Records":[]}')"
  check "ingestion rejects an object outside its routes" '{"records": 1, "outcomes": {"rejected": 1}}' \
    "$(ingest '{"Records":[{"eventSource":"aws:s3","eventName":"ObjectCreated:Put","s3":{"bucket":{"name":"placeholder-intake"},"object":{"key":"elsewhere/a.md","size":3,"versionId":"v1","sequencer":"0A"}}}]}')"
fi

if [ "$failures" -ne 0 ]; then
  docker logs aidlc-smoke-agent 2>&1 | tail -20
  docker logs aidlc-smoke-control 2>&1 | tail -20
  [ -z "$INGESTION_IMAGE" ] || docker logs aidlc-smoke-ingestion 2>&1 | tail -20
  exit 1
fi

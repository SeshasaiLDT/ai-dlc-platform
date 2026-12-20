#!/usr/bin/env bash
# A push-triggered CD run waits for CI on precisely the commit it will deploy.
set -euo pipefail
: "${BUILD:?build SHA required}" "${GITHUB_REPOSITORY:?repository required}"
[[ "$BUILD" =~ ^[0-9a-f]{40}$ ]]
for attempt in $(seq 1 90); do
  git fetch --quiet origin develop
  if [ "$BUILD" != "$(git rev-parse origin/develop)" ]; then
    echo 'A newer develop commit exists; this release must not deploy.' >&2
    exit 1
  fi
  ready=1
  for name in "$@"; do
    conclusion="$(gh api --paginate --slurp "repos/$GITHUB_REPOSITORY/commits/$BUILD/check-runs" | \
      jq -r --arg name "$name" '[.[].check_runs[] | select(.name == $name and .app.slug == "github-actions")] | sort_by(.id) | last | .conclusion // "pending"')"
    case "$conclusion" in
      success) ;;
      pending) ready=0 ;;
      *) echo "Required check $name: $conclusion" >&2; exit 1 ;;
    esac
  done
  if [ "$ready" = 1 ]; then exit 0; fi
  echo "Waiting for required checks ($attempt/90)"
  sleep 20
done
echo 'Timed out waiting for required checks.' >&2
exit 1

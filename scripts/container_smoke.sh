#!/usr/bin/env bash
# End-to-end check of the container image, as a new user would run it:
#   1. start it with no configuration, 2. deploy through the API, 3. hit the proxy,
#   4. restart the container and check the app comes back on its own.
# Usage: scripts/container_smoke.sh [image]   (default: cicd-self-healing:test)
set -euo pipefail
IMAGE="${1:-cicd-self-healing:test}"
NAME="deployer-smoke-$$"
API="http://127.0.0.1:18097"
PROXY="http://127.0.0.1:18098"

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker volume rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

wait_for() {  # wait_for URL expected_status seconds
  local url=$1 want=$2 secs=$3 code=""
  for _ in $(seq 1 $((secs * 4))); do
    code=$(curl -s -o /dev/null -w '%{http_code}' "$url" || true)
    [ "$code" = "$want" ] && return 0
    sleep 0.25
  done
  echo "timed out waiting for $url to return $want (last: $code)" >&2
  docker logs "$NAME" >&2 || true
  return 1
}

docker run -d --name "$NAME" -v "$NAME:/data" \
  -p 127.0.0.1:18097:8097 -p 127.0.0.1:18098:8098 "$IMAGE" >/dev/null
wait_for "$API/api/status" 200 30
echo "control plane up"

expect() {  # expect "output" "substring" "what"
  case "$1" in *"$2"*) ;; *) echo "FAIL: $3: got $1" >&2; docker logs "$NAME" >&2 || true; exit 1;; esac
}

out=$(curl -fsS -X POST "$API/api/deploy" -H 'content-type: application/json' -d '{"version":"smoke1"}')
expect "$out" '"status":"deployed"' "deploy"
expect "$(curl -fsS "$PROXY/work")" '"version":"smoke1"' "proxy after deploy"
echo "deploy ok, proxy serves smoke1"

out=$(curl -fsS -X POST "$API/api/deploy" -H 'content-type: application/json' -d '{"version":"smoke2"}')
expect "$out" '"status":"deployed"' "second deploy"
out=$(curl -fsS -X POST "$API/api/rollback" -H 'content-type: application/json' -d '{}')
expect "$out" '"strategy":"rollback"' "rollback"
expect "$(curl -fsS "$PROXY/work")" '"version":"smoke1"' "proxy after rollback"
echo "rollback ok, proxy serves smoke1 again"

docker restart "$NAME" >/dev/null
wait_for "$PROXY/work" 200 30
expect "$(curl -fsS "$PROXY/work")" '"version":"smoke1"' "proxy after restart"
expect "$(curl -fsS "$API/api/status")" '"action":"redeployed"' "restore result"
echo "container restarted: smoke1 restored automatically"

#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: %s <image-ref> [port]\n' "$0" >&2
}

if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage
  exit 2
fi

IMAGE_REF="$1"
PORT="${2:-18080}"
TIMEOUT_SECONDS="${CONTAINER_SMOKE_TIMEOUT_SECONDS:-30}"
POLL_INTERVAL="${CONTAINER_SMOKE_POLL_INTERVAL_SECONDS:-1}"
HEALTH_PATH="/healthz"
EXPECTED_BODY='{"status":"ok"}'

if [[ -z "$IMAGE_REF" ]]; then
  echo "ERROR: image reference must not be empty." >&2
  exit 2
fi
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "ERROR: port must be an integer between 1 and 65535." >&2
  exit 2
fi
if ! [[ "$TIMEOUT_SECONDS" =~ ^[0-9]+$ ]] || (( TIMEOUT_SECONDS < 1 )); then
  echo "ERROR: CONTAINER_SMOKE_TIMEOUT_SECONDS must be a positive integer." >&2
  exit 2
fi
if ! [[ "$POLL_INTERVAL" =~ ^(0[.][0-9]+|[1-9][0-9]*([.][0-9]+)?)$ ]]; then
  echo "ERROR: CONTAINER_SMOKE_POLL_INTERVAL_SECONDS must be a positive number." >&2
  exit 2
fi

CONTAINER_ID=""
LAST_STATUS=""
LAST_BODY=""

# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
  if [[ -n "$CONTAINER_ID" ]]; then
    docker rm -f "$CONTAINER_ID" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

show_logs() {
  if [[ -n "$CONTAINER_ID" ]]; then
    echo "--- container logs (${CONTAINER_ID}) ---" >&2
    docker logs "$CONTAINER_ID" >&2 || true
  fi
}

fail() {
  echo "ERROR: $*" >&2
  show_logs
  exit 1
}

CONTAINER_ID="$(docker run --detach --rm -p "127.0.0.1:${PORT}:8000" "$IMAGE_REF")" \
  || fail "failed to start container from ${IMAGE_REF}"

if [[ -z "$CONTAINER_ID" ]]; then
  fail "docker run did not return a container id"
fi

deadline=$((SECONDS + TIMEOUT_SECONDS))
while (( SECONDS < deadline )); do
  response="$(curl --silent --show-error --max-time 2 \
    --write-out $'\n%{http_code}' \
    "http://127.0.0.1:${PORT}${HEALTH_PATH}" 2>/dev/null)" || {
    sleep "$POLL_INTERVAL"
    continue
  }
  LAST_STATUS="${response##*$'\n'}"
  LAST_BODY="${response%$'\n'*}"
  NORMALIZED_BODY="$(printf '%s' "$LAST_BODY" | tr -d '[:space:]')"
  if [[ "$LAST_STATUS" == "200" && "$NORMALIZED_BODY" == "$EXPECTED_BODY" ]]; then
    echo "Container smoke check passed: ${IMAGE_REF} ${HEALTH_PATH} returned HTTP 200 ${EXPECTED_BODY}"
    exit 0
  fi
  sleep "$POLL_INTERVAL"
done

fail "container did not serve HTTP 200 ${EXPECTED_BODY} at http://127.0.0.1:${PORT}${HEALTH_PATH} within ${TIMEOUT_SECONDS}s (last status: ${LAST_STATUS:-none}, last body: ${LAST_BODY:-none})"

#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Usage: %s --revision <revision> [--output <file>] <image-ref>...\n' "$0" >&2
}

REVISION=""
OUTPUT_FILE="${GITHUB_OUTPUT:-}"
REQUESTED_TAGS=()
# Word/context-bounded auth failure markers; avoids matching image names or
# tags that merely contain substrings like "token", "credential", "401" or "403".
AUTH_ERROR_PATTERN='(^|[^0-9A-Za-z_./:-])((unauthori[sz]ed|unauthenticated|forbidden|denied|authori[sz](e|es|ed|ing|ation|ations)|authenticat(e|es|ed|ing|ion|ions)|permission|401|403)|(auth([[:space:]]*:[[:space:]]*|[[:space:]]+)(fail(ed|ure|ures|s)?|error|errors|denied|required|rejected|invalid))|((token|credentials?)[[:space:]]+([A-Za-z]+[[:space:]]+){0,2}(expired|invalid|missing|required|denied|rejected|failed|failure|bad|unavailable|error|errors|not[[:space:]]+found))|((invalid|missing|rejected|expired|bad|wrong|incorrect|unavailable|denied|failed)[[:space:]]+(token|credentials?)))([^0-9A-Za-z_./-]|\.([[:space:]]|$)|$)'

while [[ $# -gt 0 ]]; do
  case "$1" in
    --revision)
      if [[ $# -lt 2 ]]; then
        usage
        exit 2
      fi
      REVISION="$2"
      shift 2
      ;;
    --revision=*)
      REVISION="${1#*=}"
      shift
      ;;
    --output)
      if [[ $# -lt 2 ]]; then
        usage
        exit 2
      fi
      OUTPUT_FILE="$2"
      shift 2
      ;;
    --output=*)
      OUTPUT_FILE="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while [[ $# -gt 0 ]]; do
        REQUESTED_TAGS+=("$1")
        shift
      done
      ;;
    -*)
      printf 'ERROR: unknown option: %s\n' "$1" >&2
      usage
      exit 2
      ;;
    *)
      REQUESTED_TAGS+=("$1")
      shift
      ;;
  esac
done

if [[ -z "$REVISION" ]]; then
  echo "ERROR: --revision must not be empty." >&2
  usage
  exit 2
fi
if [[ ${#REQUESTED_TAGS[@]} -eq 0 ]]; then
  echo "ERROR: at least one image tag is required." >&2
  usage
  exit 2
fi

TMP_DIR="$(mktemp -d)"
# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

extract_revision_label() {
  python3 -c '
import json
import sys

try:
    image = json.load(sys.stdin)
except Exception:
    sys.exit(1)

if not isinstance(image, dict):
    sys.exit(1)

labels = None
for config_key in ("config", "Config"):
    config = image.get(config_key)
    if not isinstance(config, dict):
        continue
    for labels_key in ("Labels", "labels"):
        candidate = config.get(labels_key)
        if isinstance(candidate, dict):
            labels = candidate
            break
    if labels is not None:
        break

if labels is None:
    labels = {}

revision = labels.get("org.opencontainers.image.revision", "")
if revision is None:
    revision = ""
print(revision)
'
}

push_tags=()
skip_tags=()

for tag in "${REQUESTED_TAGS[@]}"; do
  if [[ -z "$tag" ]]; then
    echo "ERROR: empty image tag is not allowed." >&2
    exit 2
  fi

  inspect_error_file="${TMP_DIR}/inspect.err"
  : > "$inspect_error_file"
  if inspect_output="$(
    docker buildx imagetools inspect \
      --platform "${GUARD_INSPECT_PLATFORM:-linux/amd64}" \
      --format '{{json .Image}}' \
      "$tag" 2>"$inspect_error_file"
  )"; then
    :
  else
    inspect_error="$(cat "$inspect_error_file")"
    classification_error="$(sed -E 's/(^|[[:space:]])[Ee][Rr][Rr][Oo][Rr]:[[:space:]]*/\1/g' <<<"$inspect_error")"
    if grep -Eiq "$AUTH_ERROR_PATTERN" <<<"$classification_error"; then
      echo "ERROR: failed to inspect existing tag ${tag}: ${inspect_error}" >&2
      exit 1
    fi
    if grep -Eiq \
      '((^|[[:space:]:])(manifest unknown|no such manifest)([[:space:]:]|$))|((^|[[:space:]])(([A-Za-z0-9._-]+(:[0-9]+)?([/.][A-Za-z0-9._-]+)+(:[A-Za-z0-9._-]+)?)|([A-Za-z0-9._-]+:[A-Za-z0-9._-]+)):[[:space:]]?not found[[:space:]]*$)' \
      <<<"$classification_error"; then
      echo "Tag ${tag} is not present in the registry yet; it will be published."
      push_tags+=("$tag")
      continue
    fi
    echo "ERROR: failed to inspect existing tag ${tag}: ${inspect_error}" >&2
    exit 1
  fi

  if ! existing_revision="$(printf '%s' "$inspect_output" | extract_revision_label)"; then
    echo "ERROR: could not read OCI labels for existing tag ${tag}; refusing to overwrite." >&2
    exit 1
  fi
  if [[ -z "$existing_revision" ]]; then
    echo "ERROR: existing tag ${tag} has no org.opencontainers.image.revision label; refusing to overwrite." >&2
    exit 1
  fi
  if [[ "$existing_revision" == "$REVISION" ]]; then
    echo "Tag ${tag} already points at revision ${REVISION}; skipping republish."
    skip_tags+=("$tag")
    continue
  fi
  echo "ERROR: existing tag ${tag} points at revision ${existing_revision}, not ${REVISION}; refusing to overwrite." >&2
  exit 1
done

append_output() {
  if [[ -n "$OUTPUT_FILE" ]]; then
    printf '%s\n' "$1" >> "$OUTPUT_FILE"
  else
    printf '%s\n' "$1"
  fi
}

write_scalar_output() {
  append_output "${1}=${2}"
}

write_multiline_output() {
  local key="$1"
  shift
  local delimiter="__GUARD_${key}_EOF__"
  append_output "${key}<<${delimiter}"
  if (( $# > 0 )); then
    local item
    for item in "$@"; do
      append_output "$item"
    done
  fi
  append_output "$delimiter"
}

should_publish="false"
if [[ ${#push_tags[@]} -gt 0 ]]; then
  should_publish="true"
fi

write_scalar_output "should_publish" "$should_publish"
if [[ ${#push_tags[@]} -gt 0 ]]; then
  write_multiline_output "push_tags" "${push_tags[@]}"
else
  write_multiline_output "push_tags"
fi
if [[ ${#skip_tags[@]} -gt 0 ]]; then
  write_multiline_output "skip_tags" "${skip_tags[@]}"
else
  write_multiline_output "skip_tags"
fi

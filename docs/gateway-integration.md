# Gateway HTTP API and Read-Only Integration

This slice exposes the investigator as a running HTTP service for one AFK run.
It authenticates a read-only Gateway lookup with runtime configuration, maps
the Gateway response into source-linked evidence, applies the deterministic
rules from the versioned contract, and returns a contract-valid investigation
result. Issue #3 adds read-only AWX job/execution evidence and proven execution
bindings (`docs/awx-integration.md`) before the same rules produce the combined
decision. Required baseline Gateway and configured AWX evidence is collected
deterministically before any model-directed work, including when an
investigation model is configured. The approved issue #17 bounded LangGraph
loop may then request only allowlisted read-only supplemental AWX inspections
within fixed limits (`docs/graph-investigation.md`). Issue #5 attaches a
LangChain explanation after the deterministic response is validated
(`docs/explanations.md`); when no explanation runtime configuration is
supplied, the response includes a structured `unknown`/`not_configured`
explanation state. Contract-1.1 responses include the required advisory
`summary`. PR container builds and smoke checks are documented in
`docs/container-builds.md`; image publishing remains out of scope.

## Running the service

```bash
export AFK_GATEWAY_BASE_URL="https://gateway.internal.example"
export AFK_GATEWAY_TOKEN="..."  # inject from a secret store at runtime
export AFK_API_AUTH_TOKEN="..."  # required for POST /v1/investigations in production
uvicorn afk_investigator.api:create_app --factory
# or, after `pip install -e .`:
afk-investigator-api
```

Optional process settings for the console entry: `AFK_INVESTIGATOR_HOST`
(default `127.0.0.1`) and `AFK_INVESTIGATOR_PORT` (default `8000`).

| Variable | Meaning |
| --- | --- |
| `AFK_GATEWAY_BASE_URL` | Gateway base URL supplied at runtime. Must be `http`/`https` with no userinfo, query or fragment. Trailing `/` is normalized away. |
| `AFK_GATEWAY_TOKEN` | Bearer credential supplied at runtime. Sent only in the `Authorization` header; never returned, logged or included in errors. |

Tests and embedders can inject configuration or a client directly:
`create_app(config=GatewayConfig(...), clock=..., transport=...)` or
`create_app(client=...)`. `GatewayConfig.from_env()` reads the same variables.

## Request admission and authentication

`POST /v1/investigations` is protected by application middleware before any
body parsing, query validation or source lookup:

1. **Bearer-token authentication** — when `AFK_API_AUTH_TOKEN` is configured,
   callers must send `Authorization: Bearer <token>`. The token comparison uses
   `hmac.compare_digest` (constant time). Missing, malformed or wrong
   credentials get HTTP 401 with `WWW-Authenticate: Bearer`, a bounded
   contract-valid `invalid_request`/`rejection` error (`Authentication
   required.`) and no credential echo. Neither the configured token nor the
   supplied header is logged.
2. **Rate limit** — an in-process fixed window rejects excess authorized
   requests with HTTP 429, a bounded `Retry-After` header (1–3600 seconds) and a
   bounded error (`Rate limit exceeded.`, detail `request`/`rate_limited`).
3. **Concurrency limit** — at most `AFK_API_MAX_CONCURRENT_REQUESTS`
   investigations run at once. A bounded wait queue
   (`AFK_API_QUEUE_TIMEOUT_SECONDS`, default `0` for immediate rejection)
   rejects overflow with HTTP 429, `Retry-After` and a bounded error (`Too many
   concurrent requests.`, detail `request`/`concurrency_limited`).

`GET /healthz` is always exempt from authentication and both limits so liveness
and readiness probes keep working. Unauthorized requests are rejected before
the body is read or any Gateway/AWX/model work starts; rate-limited and
overflowing requests never reach the investigation service.

| Variable | Meaning |
| --- | --- |
| `AFK_API_AUTH_TOKEN` | Required API bearer token for `POST /v1/investigations`. When unset, authentication is disabled with a warning for backward compatibility; production deployments must set a non-empty secret and inject it from a secret store at runtime. |
| `AFK_API_RATE_LIMIT_REQUESTS` | Maximum authorized `POST /v1/investigations` requests per fixed window per process; positive integer, default `60`. |
| `AFK_API_RATE_LIMIT_WINDOW_SECONDS` | Fixed rate-limit window in seconds; positive number, default `60`. |
| `AFK_API_MAX_CONCURRENT_REQUESTS` | Maximum in-flight `POST /v1/investigations` requests per process; positive integer, default `4`. |
| `AFK_API_QUEUE_TIMEOUT_SECONDS` | Bounded wait for a concurrency slot before returning 429; non-negative number, default `0` (reject immediately). |

Invalid or non-positive limit values fall back to the safe defaults. Tests and
embedders can inject `create_app(admission_config=AdmissionConfig(...))` or
`AdmissionConfig.from_env(environ)`; `AdmissionConfig` excludes the token from
its `repr`.

Limits are per process (per Uvicorn worker/replica). For multi-worker or
multi-replica deployments, combine the application middleware with rate and
connection limits at the existing trusted ingress/reverse proxy and shared
upstream capacity controls; keep `AFK_API_AUTH_TOKEN` enabled even when an
ingress also authenticates callers. Terminate TLS at the trusted ingress,
forward the `Authorization` header without logging it, exempt `/healthz` from
ingress authentication/rate limits, and cap request body size (the app still
enforces 64 KiB). Never place credentials in images, build args or committed
environment files.

## Endpoints

### `POST /v1/investigations`

The body must be strict JSON containing only `afk_run_id` (the issue #1 request
contract, validated with `validation_errors(payload, kind="request")`):

```json
{"afk_run_id": "run-2026-001"}
```

Success returns HTTP 200 with a contract-1.1 response document
(`"schema_version": "1.1"`, including the required `summary`); the service
validates it through `afk_investigator.validate.validate_document` before
returning. Contract-1.0 response documents remain accepted by the validator
for backward compatibility. `decision` and `failure_stage` are computed only
by `afk_investigator.rules` over returned evidence.

Rejections are contract-valid error documents, never stack traces:

| HTTP | `error.code` | `error.kind` | Cause |
| --- | --- | --- | --- |
| 400 | `invalid_request` | `rejection` | Malformed JSON, empty body, invalid UTF-8, duplicate JSON object keys, or non-standard constants. |
| 401 | `invalid_request` | `rejection` | Missing, malformed or wrong `Authorization: Bearer` token when `AFK_API_AUTH_TOKEN` is configured. Fixed message `Authentication required.` and `authorization`/`unauthorized` detail; no credential echo. |
| 404 | `not_found` | `error` | Unknown path or trailing-slash mismatch (redirects are disabled). Message is always `"Resource not found."`; the requested path is never reflected. |
| 405 | `invalid_request` | `rejection` | Wrong HTTP method for an existing path (for example `GET /v1/investigations` or `POST /healthz`). Message is always `"Method not allowed."` with fixed `method`/`method_not_allowed` details. |
| 413 | `invalid_request` | `rejection` | Request body exceeds 64 KiB (`MAX_REQUEST_BODY_BYTES`); fixed `body`/`body_too_large` detail. |
| 422 | `invalid_request` | `rejection` | Body fails the request schema (missing, extra, wrong-type, empty or whitespace-containing `afk_run_id`), or unexpected query parameters are supplied. |
| 429 | `invalid_request` | `rejection` | Authorized request exceeds the rate limit or concurrency bound. Fixed message and `request`/`rate_limited` or `request`/`concurrency_limited` detail, plus bounded `Retry-After` header. |
| 500 | `internal_error` | `error` | Unexpected internal failure. Message is always `"Internal server error."`; no internal detail is exposed. |

Missing, malformed or extra/ambiguous input, unauthorized requests, admission
rejections, unknown paths and wrong methods make zero Gateway/AWX/model calls.
A caller cannot supply a Gateway URL, path, header or credentials.

### `GET /healthz`

Returns HTTP 200 `{"status": "ok"}` without contacting the Gateway. It is exempt
from authentication and admission limits.

## Read-only Gateway request

Location and credentials come only from runtime configuration. The bounded
LangGraph loop, when an investigation model is configured, gathers Gateway
once and exposes no Gateway tool, so the same two read-only Gateway requests
are issued per run lookup even with the investigation model configured. The
client first reads canonical run metadata, then when that succeeds reads the
run's execution bindings:

```http
GET <normalized AFK_GATEWAY_BASE_URL>/api/v1/afk/runs/<encoded afk_run_id>
Authorization: Bearer <AFK_GATEWAY_TOKEN>
Accept: application/json
```

```http
GET <normalized AFK_GATEWAY_BASE_URL>/api/v1/afk/executions/runs/<encoded afk_run_id>
Authorization: Bearer <AFK_GATEWAY_TOKEN>
Accept: application/json
```

- Both endpoints are `GET`-only reads; there is no code path for writes,
  launches, cancels or mutations. The bindings request is skipped when the
  run-detail request fails or returns no match. When the run-detail request
  succeeds but the bindings lookup fails (transport error, non-200 response,
  invalid JSON or shape, duplicate/wrong-identity bindings, oversized response
  or deadline expiry), the mapped run evidence and run uncertainties are
  retained, `execution_bindings` stays empty, and a `missing`
  `execution_binding` uncertainty records the binding lookup failure. The
  Gateway source state still reports the failure status/detail, so
  deterministic rules fail closed (`source.unavailable`).
- `afk_run_id` is percent-encoded as a single path segment (including `/` and
  dots) to avoid path traversal or dot-segment normalization.
- Redirects are not followed and environment proxies are ignored, so the
  bearer token cannot be forwarded to another location.
- Source links are built from the configured base URL and encoded identifiers;
  URLs or links from the Gateway response are never trusted.

## Gateway wire shape

Both endpoints require the Admin API Key bearer token and use the shared
Gateway envelope: success `{"status": "ok", "data": ...}`; error
`{"status": "error", "error": {"code": "...", "message": "..."}}`.

Canonical run detail `GET /api/v1/afk/runs/{afk_run_id}` returns
`{"status": "ok", "data": AFKRunDetail}`. `data` includes `run`, `outcome`,
`issues`, `change_requests`, `reviews`, `commits`, `merge_events`, `sessions`,
`agents`, `usage`, and `data.run` (`AFKRunSummary`) contains `afk_run_id`,
`provider`, `title`, `started_at`, `finished_at`, `outcome_status`,
`first_seen_at`, `last_seen_at`, `repository`, `trigger_type`,
`logical_target`, `actor`, `runner`, `recovered_from_afk_run_id` and
`change_request`:

```json
{
  "status": "ok",
  "data": {
    "run": {
      "afk_run_id": "run-2026-001",
      "title": "Successful run",
      "started_at": "2026-12-18T03:36:40Z",
      "finished_at": "2026-12-18T03:36:58Z",
      "outcome_status": "merged",
      "repository": "example/repository",
      "trigger_type": "issue",
      "logical_target": "issue:34",
      "actor": "tester",
      "runner": "runner-1",
      "recovered_from_afk_run_id": null,
      "change_request": "https://example.invalid/pr/1"
    },
    "outcome": {"status": "merged"},
    "issues": [],
    "change_requests": [],
    "reviews": [],
    "commits": [],
    "merge_events": [],
    "sessions": [],
    "agents": [],
    "usage": {}
  }
}
```

There is no `run.status` field: lifecycle is represented by `outcome_status`
(`merged`, `closed`, `abandoned`, `open` or null) and per-execution outcomes on
bindings. `outcome_status` maps directly to contract `run_outcome` evidence;
null/blank becomes `not_established` and unrecognized values become `unknown`.
Run timestamps (`finished_at`, `started_at`, `last_seen_at`, `first_seen_at`)
supply the evidence `observed_at` when valid RFC 3339, otherwise the injected
clock's current UTC time is used.

Execution bindings `GET /api/v1/afk/executions/runs/{afk_run_id}` returns
`{"status": "ok", "data": [ExecutionBindingReadResponse, ...]}`:

```json
{
  "status": "ok",
  "data": [
    {
      "binding_id": "exec-1",
      "afk_run_id": "run-2026-001",
      "awx_job": {"job_id": "job-101", "job_template_id": 501},
      "external_session_id": null,
      "external_session_ids": [],
      "outcome": "completed",
      "stage": "develop_loop",
      "started_at": "2026-12-18T03:36:40Z",
      "finished_at": "2026-12-18T03:36:59Z",
      "failure_reason": null,
      "failure_summary": null,
      "branch": "afk/issue-34",
      "title": "Implement fix"
    }
  ]
}
```

- `data.run` is required, must be an object and must identify the requested
  `afk_run_id`; a different run identity is a source failure. `outcome_status`
  accepts `merged`, `closed`, `abandoned`, `open` or null.
- Bindings `data` must be a list. Each binding needs a unique non-empty
  `binding_id`; optional `afk_run_id`, when present, must match the requested
  run. `awx_job` is optional and carries `job_id` (non-empty string) and
  `job_template_id` (positive integer); a legacy top-level `job_id` is accepted
  as a fallback only when the nested identifier is absent. `external_session_id`
  is an optional non-empty string and `external_session_ids` an optional list
  of unique non-empty strings; a legacy binding-level `session_id` is accepted
  as an explicit fallback in the precedence `external_session_id` ->
  `session_id` -> first `external_session_ids` (never inferred). The Gateway
  read schema exposes `stage` as a nullable persisted string: canonical
  `develop_loop`, `mr_reviewer`, `mr_developer` values map through and any
  other persisted string maps to `null` (non-string values fail closed as a
  shape error). `outcome` accepts the Gateway enum `running`, `completed`,
  `failed`, `cancelled` or null and maps deterministically to contract
  `execution_status` values `running`, `succeeded`, `failed`, `cancelled`.
- Optional binding timestamps (`started_at`, `finished_at`) must be valid RFC
  3339 date-times to be mapped; absent or invalid values map to null and the
  injected clock's current UTC time supplies the evidence `observed_at`.
  `failure_reason` and `failure_summary` are preserved when non-empty strings.
- A binding references the job/session association only; it is never merged
  into the run identity. For Gateway bindings the canonical `binding_id` is
  used as `execution_id` and each binding yields its own
  `ev-gw-execution-<binding_id>` evidence item.
- The Gateway client maps every returned binding. When more than
  `MAX_JOB_RECORDS` (`50`) unique AWX jobs are bound, the graph fails the AWX
  lookup closed before dispatch using the same limit as the AWX client
  (`docs/awx-integration.md`), emitting a `missing` `execution_binding`
  uncertainty instead of truncating bindings silently.

Recorded fixtures live in `tests/fixtures/gateway/` (run detail and execution
bindings envelopes for success, failure with recovery execution, multi-session
executions, empty evidence/missing outcome, run not found, credential
rejection, and a fixture modeled on the verified live run
`01MA67RHF2B43E3TCM9EM43WRJ` with bindings for jobs `18040` and `18042`). The
tests serve them through a real local HTTP stub on `127.0.0.1` and use no live
credentials.

## Response mapping

Source links are based on the configured base URL:

- Run: `<base>/api/v1/afk/runs/<encoded afk_run_id>`
- Execution bindings: `<base>/api/v1/afk/executions/runs/<encoded afk_run_id>`
- Execution evidence: `<bindings-link>#execution-<encoded execution_id>`
- Binding: `<bindings-link>#binding-<encoded binding_id>`

Mapped evidence and bindings:

| Gateway data | Contract output |
| --- | --- |
| `data.run.outcome_status` | `ev-gw-run`: `source: gateway`, `fact_kind: run_outcome`, `identity.execution_id: null`, canonical outcome value, run source link. |
| Each binding `outcome` | `ev-gw-execution-<binding_id>`: `source: gateway`, `fact_kind: execution_status`, `execution_id` = `binding_id`, mapped value (`completed -> succeeded`, `failed -> failed`, `cancelled -> cancelled`, `running -> running`). |
| Binding `binding_id`, `awx_job.job_id` (or legacy `job_id`), `external_session_id`/`external_session_ids` (or legacy `session_id`), `stage`, `outcome`, timestamps and failure fields | `execution_bindings[]` with `status: established`, Gateway source link and execution evidence id, plus mapped `job_id`, `session_id`, `external_session_id`, `external_session_ids`, `stage`, `outcome`, `job_template_id`, `started_at`, `finished_at`, `failure_reason` and `failure_summary`. |
| Binding without `job_id`/session identity | `status: missing`, null ids/source link, empty `evidence_ids`, plus an `execution_binding` `missing` uncertainty. |
| Missing or blank `outcome_status` / binding `outcome` | Evidence `fact_state: not_established`, `fact_value: null`, plus a `missing` uncertainty (`evidence` / `execution_outcome`). No value is guessed. |
| Unrecognized `outcome_status` / binding `outcome` | Evidence `fact_state: unknown`, `fact_value: null`, plus an `unknown` uncertainty. No value is guessed. |
| Error envelope or missing/mistyped `status`/`data` fields | Source failure (`failed`); raw body/message never exposed. |

When AWX runtime configuration is absent (for example gateway-only tests),
only the `gateway` source is queried, so `source_states` contains one Gateway
state and evidence/bindings never claim AWX data. When AWX is configured, the
service gathers required baseline AWX job evidence alongside Gateway evidence
before applying the deterministic rules, regardless of whether an
investigation model is configured; model choice, failure or unavailability
cannot skip that baseline. The approved bounded LangGraph loop may request
only allowlisted read-only supplemental AWX inspections afterwards; see
`docs/awx-integration.md` and `docs/graph-investigation.md`.

### HTTP and source-state handling

Every Gateway non-success remains a contract-valid investigation response with
a structured `source_states[]` entry (deterministic rules then select the
decision, typically `insufficient_evidence` / `collect_missing_evidence`):

| Gateway result | Gateway source state | Notes |
| --- | --- | --- |
| 200 mapped (run detail + bindings) | `answered_with_match` | Evidence/bindings/uncertainties as above. |
| 404 on run detail | `answered_no_match` | No evidence; `source.no_match` rule; bindings request is skipped. |
| 404 on execution bindings | `failed` | The run matched but bindings did not; generic `HTTP 404` detail. Run evidence/uncertainties are retained with a `missing` `execution_binding` uncertainty. |
| 401 | `failed` | Detail says credentials were rejected (HTTP 401); no secret echoed. |
| 403 | `failed` | Detail says Gateway refused the request (HTTP 403). |
| Other non-200 (including 5xx/3xx) | `failed` | Detail reports only the HTTP status code; response body ignored. |
| Network error before response | `unavailable` | Generic detail; no exception text. |
| Timeout | `timed_out` | Generic detail. |
| Missing/invalid config | `failed` | No request is made; detail says base URL or credentials are missing/invalid. |
| 200 with invalid JSON, error envelope, malformed shape, duplicate ids or wrong run identity | `failed` | Generic detail; raw response/exception text is never exposed. If the failure occurs on the bindings endpoint after the run matched, mapped run evidence/uncertainties are retained with a `missing` `execution_binding` uncertainty. |

Response bodies are streamed and capped at a finite limit configured by
`AFK_GATEWAY_MAX_RESPONSE_BYTES` (default 1 MiB, 1048576 bytes) or
`GatewayConfig.max_response_bytes` / `GatewayClient(..., max_response_bytes=...)`.
A declared `Content-Length` above the cap is rejected before any body is read;
chunked or undeclared streams are aborted once the cap is crossed. Oversized
responses fail closed with `status: failed` and the fixed detail
`Gateway response exceeded the configured size limit.`; partial bodies are
never treated as healthy evidence and no raw body or credential is exposed.

## Secret handling guarantees

- The token is read only from runtime configuration and used only in the
  `Authorization` header.
- The incoming API bearer token (`AFK_API_AUTH_TOKEN`) is compared in constant
  time, never logged and never echoed in 401/429 responses or errors;
  `AdmissionConfig.repr` hides it.
- It is never placed in response bodies, contract errors, source links,
  uncertainty details, logs or exception text. Logs contain fixed event
  messages; response bodies and raw upstream bodies are never copied into
  errors.
- Base URLs containing userinfo/query/fragment are rejected to keep
  credentials out of constructed source links.
- The service has no write path and no caller-controlled URL configuration.

## Tests

```bash
python3 -m pytest -q
```

`tests/test_api.py` covers the HTTP endpoint via FastAPI `TestClient` against a
local stub HTTP server: successful run, deterministic repeatability, run not
found, empty evidence/outcome, credential rejection, Gateway 5xx failure,
invalid inputs/no Gateway call, runtime env configuration, missing
configuration, the two canonical Gateway GET routes, and secret redaction in
responses/logs. `tests/test_gateway.py` covers base URL normalization,
configuration guards, transport failures, error envelopes and malformed
responses, GET-only/auth-header behavior on both canonical routes, path
encoding, canonical `outcome_status` and execution-outcome mapping, binding
field mapping (including `awx_job.job_id`, session attribution, stage,
timestamps and failure fields), and identity-preserving mapping.
`tests/test_gateway_live.py` is a gated live check (skipped unless
`AFK_GATEWAY_LIVE_TEST=1` and live Gateway runtime configuration is present)
for run `01MA67RHF2B43E3TCM9EM43WRJ` returning established bindings for AWX
jobs `18040` and `18042`. Combined Gateway + AWX behavior is covered in
`docs/awx-integration.md` and `tests/test_awx_service.py`. Bounded graph API behavior is covered in
`docs/graph-investigation.md` and `tests/test_graph.py`. Request admission
(applied at the application middleware boundary) is covered by
`tests/test_api_admission.py`: unauthorized requests rejected before sources
with no credential echo/logging, `GET /healthz` exemption, bounded 429
rate-limit/concurrency responses with `Retry-After`, concurrency slot release
and bounded queue wait, env/DI configuration, and hidden token `repr`. Issue #1
tests remain unchanged and green.

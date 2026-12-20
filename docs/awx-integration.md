# AWX Read-Only Integration and Execution Bindings

Issue #3 extends the one-run investigation with read-only AWX job and execution
evidence. The service still gathers the Gateway evidence documented in
`docs/gateway-integration.md`, merges configured AWX job evidence with it as
part of the required baseline, and lets only the deterministic rule table in
`src/afk_investigator/rules.py` select `decision` and `failure_stage`. When no
explanation runtime configuration is supplied, responses include a structured
`unknown`/`not_configured` explanation state (`docs/explanations.md`); an
explanation can never change AWX-facing decisions or authorize AWX action.

Required AWX job evidence is gathered deterministically alongside Gateway
evidence as part of the required baseline, regardless of whether an
investigation model is configured. This baseline collection starts with one
`GET` per configured investigation, follows only validated same-origin
job-list `next` links within a documented page/record cap and the shared
budget, and cannot be skipped by model choice, unavailability or failure; the
deterministic rules produce `decision` and `failure_stage` from the baseline
independently of the model. The response `summary` is advisory and never
changes deterministic fields.

On top of that baseline, the bounded LangGraph investigation may request only
allowlisted, narrowly scoped, read-only supplemental AWX job templates across
the four implemented inspection families (Kubernetes `cluster_overview`,
OpenCode activity, OpenCode runner and FastAPI Gateway). It is limited to at
most 3 supplemental inspection tool launches per investigation, within the
shared request budget and 180-second hard deadline, capped at 50 evidence
records; each launch is one allowlisted launch `POST`, bounded status `GET`
polls up to `MAX_JOB_POLLS` (`600`) and one bounded events `GET`. AWX
job-event JSON is normalized into existing evidence contracts, and missing
templates, malformed or unavailable event data, timeouts and tool failures are
informational or partial (`docs/graph-investigation.md`). Supplemental
inspections never replace or alter required baseline evidence. Sanitized
supplemental result envelopes are also returned in the optional,
backward-compatible response `inspections` array.

The baseline AWX lookup is strictly read-only: each lookup issues an initial
HTTP `GET` to the job-list endpoint and may issue bounded `GET` requests to
validated same-origin job-list `next` pages, never follows redirects, ignores
environment proxies, and has no code path to launch, retry, cancel, edit,
create or delete an AWX job, workflow, template or any other AWX resource. Supplemental
inspections are limited to the approved read-only job templates and have no
remediation, mutation or recovery path. All four allowlisted read-only
families are implemented. For the Kubernetes `cluster_overview` family, the
adapter may issue `POST
<base>/api/v2/job_templates/500/launch/` (only template #500 with fixed
`query` and configured `cluster_context` extra vars), then `GET
<base>/api/v2/jobs/<job_id>/` and `GET
<base>/api/v2/jobs/<job_id>/events/?page_size=50`; no other template, target,
URL, command, namespace or write endpoint is reachable. For OpenCode activity,
the adapter may issue `POST <base>/api/v2/job_templates/219/launch/` only with
the fixed `opencode_activity` query, the configured trusted `database_path`
extra var, and a `session_id` proven from the requested run's established
execution bindings (matching baseline evidence), followed by the same status and
bounded event reads; the model never supplies the database path or session. For
the OpenCode runner, the adapter may issue `POST
<base>/api/v2/job_templates/303/launch/` only with the fixed `opencode_runner`
query and a `session_id` proven from the requested run's established execution
bindings (matching baseline evidence), followed by the same status and bounded
event reads; the model never supplies a target, session, process identifier,
command or flag. The OpenCode runner requires no additional runtime variable
beyond the configured AWX base URL and token; template #303 defines the fixed
read-only runner target inventory. For the FastAPI Gateway, the adapter may
issue `POST <base>/api/v2/job_templates/<configured-template-id>/launch/` (the
trusted configured template identifier, default approved #507) only with the
fixed `fastapi_gateway` query and the configured trusted `gateway_url`,
`namespace` and `pod` extra vars (matching the
`fastapi_gateway_inspection.yml` read-only playbook), followed by the same
status and bounded event reads; the model never supplies a template identifier,
host, URL, namespace, pod, command, metric name or target. The tool is exposed
only when the AWX client, all three trusted target values and a valid trusted
FastAPI Gateway template identifier are configured. The template identifier
comes from trusted runtime configuration
`AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` (default approved `507`; an explicitly
set value must be a positive integer in the FastAPI Gateway approved allowlist,
currently `507`, otherwise the `fastapi_gateway` tool is left
unexposed/fail-closed). The template identifier and target values come only
from trusted runtime configuration; the adapter and AWX launch use only those
trusted configured values, and they are never supplied by the model.

## Runtime configuration

| Variable | Meaning |
| --- | --- |
| `AFK_AWX_BASE_URL` | AWX API base URL supplied at runtime. Must be `http`/`https` with no userinfo, query or fragment. Trailing `/` is normalized away; an optional path prefix is preserved. |
| `AFK_AWX_TOKEN` | Bearer credential supplied at runtime. Sent only in the `Authorization` header; never returned, logged or included in errors or source links. |
| `AFK_AWX_TIMEOUT_SECONDS` | Optional positive float request timeout; defaults to 5 seconds. Invalid/non-positive values use the default. |
| `AFK_AWX_CLUSTER_CONTEXT` | Explicit configured public-cluster context for the allowlisted Kubernetes `cluster_overview` supplemental inspection (template #500). Required to expose the `cluster_overview` model tool; never supplied by the model. |
| `AFK_AWX_OPENCODE_DATABASE_PATH` | Trusted absolute database path pinned for the allowlisted OpenCode session-activity supplemental inspection (template #219, `session_activity.yml` playbook). Required to expose the `opencode_activity` model tool; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_URL` | Trusted normalized `http`/`https` FastAPI Gateway target base URL with no userinfo, query or fragment, used for the allowlisted `/health`, `/ready` and `/metrics` probes (template #507, `fastapi_gateway_inspection.yml` playbook). Required (with namespace and pod) to expose the `fastapi_gateway` model tool; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE` | Trusted Kubernetes namespace for the allowlisted bounded pod-log read (template #507). Required (with URL and pod) to expose `fastapi_gateway`; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_POD` | Trusted pod name for the allowlisted bounded pod-log read (template #507). Required (with URL and namespace) to expose `fastapi_gateway`; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` | Trusted FastAPI Gateway AWX job template identifier (template #507 is the approved default and only allowlisted value currently). Must be a positive integer in the FastAPI Gateway approved allowlist; an explicitly invalid or out-of-allowlist value leaves the `fastapi_gateway` tool unexposed; never supplied by the model. |

Tests and embedders can inject configuration, a client or a transport:

```python
create_app(
    config=GatewayConfig(base_url=..., token=...),
    awx_config=AwxConfig(base_url=..., token=...),
    clock=lambda: "2026-12-18T03:37:00Z",
)
# or
create_app(client=gateway_client, awx_client=awx_client)
```

`AwxClient` accepts an `httpx` transport via `transport=`/`awx_transport=` and a
clock via `clock=` for deterministic tests. `AwxConfig.from_env()` reads the
runtime variables above; `create_app(...)` also accepts the trusted inspection
targets directly as `cluster_context=`, `opencode_database_path=`,
`fastapi_gateway_url=`, `fastapi_gateway_namespace=`,
`fastapi_gateway_pod=` and `fastapi_gateway_template_id=` (with matching fields
on `AwxConfig`, including `fastapi_gateway_template_id`; an absent template
identifier uses the approved default `507`). Invalid, incomplete or missing
trusted target values simply leave the corresponding tool unexposed; an
explicitly invalid or out-of-allowlist FastAPI Gateway template identifier
leaves `fastapi_gateway` unexposed/fail-closed.
`AwxClient.launch_approved_inspection_job` pins supplied extra-var values to
trusted `AwxConfig` values (`cluster_context`, `database_path` and the FastAPI
Gateway `gateway_url`/`namespace`/`pod` target values and template identifier)
in addition to format and allowlist checks, so supplied values must equal the
trusted configuration rather than merely match the expected format.

If no AWX configuration is supplied (neither base URL nor token), AWX is not
queried and no `awx` entry is added to `source_states`; this preserves
gateway-only behaviour and issue #1/#2 tests. A partially configured or invalid
AWX configuration (for example a base URL without a token) is treated as an
explicit source failure rather than silently omitted.

## Read-only AWX request and wire shape

Location and credentials come only from runtime configuration. Each lookup
starts with one HTTP `GET` for the requested AFK run:

```http
GET <normalized AFK_AWX_BASE_URL>/api/v2/jobs/?afk_run_id=<percent-encoded afk_run_id>
Authorization: Bearer <AFK_AWX_TOKEN>
Accept: application/json
```

- `afk_run_id` is percent-encoded as a query value. No caller can supply a URL,
  path, header, credential or write verb.
- Redirect responses are not followed and environment proxies are ignored, so
  the bearer token cannot be forwarded to another location.
- When a page response contains a non-null `next` link, it must be an absolute
  or root-relative URL whose scheme, host and effective port match the
  normalized `AFK_AWX_BASE_URL` origin, whose path is exactly the configured
  `<base path>/api/v2/jobs/` endpoint, whose netloc has no userinfo, and whose
  query retains exactly one `afk_run_id` equal to the requested run. Unsafe,
  cross-origin, unexpected-endpoint, malformed, repeated or run-filter-changing
  next links fail the AWX source closed as `failed` before any credentials are
  sent to that link; rejected links are never echoed in results or logs.
- Baseline pagination is capped at `MAX_JOB_PAGES` (`10`) page requests
  (including the initial page) and `MAX_JOB_RECORDS` (`50`) raw job records
  across all pages. Exceeding either cap, or ending pagination with a reported
  `count` larger than the records retrieved, fails closed as `failed` with an
  incomplete-evidence detail; partial pages are never reported as healthy.
- The deterministic service performs one AWX job-evidence lookup per
  configured investigation as required baseline evidence, regardless of
  whether an investigation model is configured or what the model requests.
- Supplemental AWX inspections are separate from this baseline lookup: the
  model may request at most 3 supplemental inspection tool launches per
  investigation (allowlisted read-only AWX job templates), within the shared
  request budget, 180-second hard deadline and 50 evidence-record cap. Each
  launch is one allowlisted launch `POST`, bounded status `GET` polls up to
  `MAX_JOB_POLLS` (`600`) and one bounded events `GET`. AWX job-event JSON is
  normalized into existing evidence contracts, and sanitized result envelopes
  are returned in the optional, backward-compatible response `inspections`
  array (`docs/graph-investigation.md`).
- The job-list response shape (with optional `next` pagination links) is:

```json
{
  "count": 2,
  "next": null,
  "results": [
    {
      "id": "job-101",
      "status": "failed",
      "afk_run_id": "run-2026-001",
      "execution_id": "exec-1",
      "session_id": "session-101",
      "started": "2026-12-18T03:38:00Z",
      "finished": "2026-12-18T03:38:30Z"
    },
    {
      "id": "job-102",
      "status": "successful",
      "afk_run_id": "run-2026-001",
      "execution_id": "exec-2",
      "session_id": "session-102",
      "started": "2026-12-18T03:39:00Z",
      "finished": "2026-12-18T03:39:45Z"
    }
  ]
}
```

- The payload must be an object with a `results` list. `count` is optional; if
  present it must be a non-negative integer, and a final `count` larger than the
  total records retrieved across all pages fails closed as incomplete. `next`
  is optional; `null`/absent ends pagination and any other value must be a
  validated safe job-list link.
- Each result must be an object with a usable `id` (positive integer or
  non-empty string, normalized to a string job identifier). Missing IDs,
  non-object entries, non-list `results`, duplicate job IDs (within a page or
  across pages) and wrong optional field types fail the whole AWX source
  closed as `failed`; raw bodies are never exposed.
- `afk_run_id` is the explicit run binding. Without a non-blank value equal to
  the requested `afk_run_id`, the job is not attached: missing/blank declares a
  `missing` execution-binding uncertainty, while a different run identifier is
  ignored and never reassigned to the requested run.
- `execution_id` is the explicit execution identity. A job matching the run but
  lacking a non-blank `execution_id` is reported as an `ambiguous`
  execution-binding uncertainty; no evidence or binding is guessed.
- `session_id` is an optional non-empty string or `null`; blank strings are
  treated as `null`. Optional `status`, `started`, `finished` and `observed_at`
  values must be strings or `null`.
- `observed_at` for mapped evidence uses the first valid RFC 3339 value among
  `finished`, `started`, `observed_at`; otherwise the injected clock's current
  UTC time is used (deterministic fallback).

Assumed AWX job status mapping:

| AWX status | Contract `execution_status` |
| --- | --- |
| `successful`, `succeeded` | `succeeded` |
| `failed`, `error` | `failed` |
| `running` | `running` |
| `pending`, `waiting`, `new` | `pending` |
| `canceled`, `cancelled` | `cancelled` |
| `timed_out` | `timed_out` |

A missing/blank status becomes `fact_state: not_established` with a `missing`
`execution_outcome` uncertainty. An unrecognized string status becomes
`fact_state: unknown` with an `unknown` uncertainty. Neither is guessed.

### FastAPI Gateway AWX job-event JSON contract

The approved FastAPI Gateway template #507 (`fastapi_gateway_inspection.yml`)
emits one `runner_on_ok` event whose `event_data.task` is `fastapi_gateway` and
whose `event_data.res` object is:

```json
{
  "query": "fastapi_gateway",
  "target": {
    "url": "https://fastapi-gateway.example.invalid",
    "namespace": "gateway-prod",
    "pod": "fastapi-gateway-0"
  },
  "health": {
    "endpoint": "/health",
    "status_code": 200,
    "ok": true,
    "latency_ms": 12.5
  },
  "readiness": {
    "endpoint": "/ready",
    "status_code": 200,
    "ok": true,
    "latency_ms": 8.25
  },
  "pod_logs": {
    "pod": "fastapi-gateway-0",
    "lines": ["INFO request completed status=200", "DEBUG [REDACTED]"]
  },
  "metrics": {
    "http_requests_total": 1420,
    "http_request_duration_seconds": 0.1234
  }
}
```

- `query` must be the fixed `fastapi_gateway` value and `target` must exactly
  match the configured trusted URL, namespace and pod; events for any other
  scope are ignored with a sanitized warning.
- `health` must target `/health` and `readiness` must target `/ready`; each
  requires an integer HTTP `status_code` (100-599), boolean `ok` and optional
  non-negative numeric `latency_ms`. The playbook emits these as native JSON
  numbers/booleans via a single templated result object; the normalizer also
  defensively accepts bounded numeric strings (for example `"200"` and
  `"12.5"`) and boolean strings produced by Ansible template variations.
  Invalid or out-of-range probe data is rejected as malformed.
- `pod_logs.pod` must match the configured pod and `lines` is a bounded list of
  strings. Only up to 50 lines are retained; each line has control characters
  stripped, is bounded to 256 characters and sensitive lines
  (`password`/`passwd`/`secret`/`token`/`authorization`/`bearer`/`api_key`/
  `credential`/private key) are replaced with `[REDACTED]`. Raw stdout, raw
  logs, event bodies and incidental fields are never read.
- `metrics` must be a JSON object of numeric values (bounded numeric strings
  are accepted defensively the same way as probe numbers). Only allowlisted
  metric names are summarized: `http_requests_total`,
  `http_request_duration_seconds`, `http_request_duration_seconds_sum`,
  `http_request_duration_seconds_count`, `process_resident_memory_bytes`,
  `process_cpu_seconds_total` and `asgi_requests_total`. Non-allowlisted names,
  non-numeric values and raw exposition payloads are omitted or rejected with a
  sanitized warning.
- Normalized health, readiness, allowlisted numeric metric summaries, pod-log
  summary and redacted log-line facts become source-linked `awx`
  `inspection_result` evidence bounded by the shared 50-record response cap.
  Missing templates, malformed/unavailable events, timeouts and tool failures
  use the shared informational/partial envelope with sanitized warnings and
  never alter baseline evidence, deterministic decisions or failure stages.

### Deploying the updated FastAPI Gateway playbook to AWX

The FastAPI Gateway inspection playbook (`playbooks/fastapi_gateway_inspection.yml`)
marks its `/health`, `/ready` and `/metrics` probe tasks, raw pod-log retrieval,
metric extraction and intermediate-fact tasks with `no_log: true`. Raw probe
responses, `/metrics` exposition content, raw pod logs and intermediate facts
are therefore suppressed from AWX job events; only the final `fastapi_gateway`
task emits the sanitized, bounded probe/allowlisted-metric/redacted-log result
contracted above.

To deploy an updated playbook revision:

1. Commit the updated `playbooks/fastapi_gateway_inspection.yml` to the source
   repository configured on the AWX project used by template #507.
2. Update/sync that AWX project (SCM update or project sync) so the template
   runs the new revision; no template or extra-var change is required. Template
   #507 still launches the same read-only playbook with only the fixed
   `fastapi_gateway` query and trusted `gateway_url`, `namespace` and `pod`
   extra vars, and the adapter allowlist/template identifier remain unchanged.
3. Launch template #507 read-only against the configured trusted target and
   inspect its job events. The captured events for the updated run should
   contain the sanitized `fastapi_gateway` `runner_on_ok` result and no raw
   `/metrics` body, raw pod-log lines, intermediate facts or sensitive values;
   the raw probe/log tasks appear only as censored `no_log` tasks.
4. Review retention for earlier job events created before the playbook update,
   since those historical events may still retain unsuppressed raw output.

No AWX credentials, inventory or RBAC changes are introduced by this update;
the playbook remains GET-only and read-only, using the existing read-only
Kubernetes pod-log access and `kubernetes.core.k8s_log` module.

## Evidence and binding mapping

Source links are based only on the configured base URL:

- Job source link: `<base>/api/v2/jobs/<encoded job_id>/`
- Job evidence id: `ev-awx-job-<job_id>`
- AWX binding id: `awx-binding-<job_id>`

For every job with an explicit matching `afk_run_id` and `execution_id`:

| AWX data | Contract output |
| --- | --- |
| Job status | Evidence `ev-awx-job-<job_id>` with `source: awx`, job source link, `identity` `{afk_run_id, execution_id}`, `observed_at` timestamp, `fact_kind: execution_status`, mapped `fact_state`/`fact_value`. |
| Job `id` and optional `session_id` | `execution_bindings[]` entry `awx-binding-<job_id>` with `status: established`, `source: awx`, `job_id`, `session_id`, job source link, and the job evidence id. |

Binding proof requires both the explicit matching run identifier and a
non-blank execution identity. Missing, foreign, conflicting or ambiguous
bindings are never guessed or reassigned:

- Missing run identity → `missing` uncertainty, no attached evidence/binding.
- Different run identity → ignored, never attached to the requested run.
- Missing execution identity → `ambiguous` uncertainty, no attached
  evidence/binding.
- Conflicting execution association (for example AWX says execution `exec-1`
  belongs to a different job or session than the Gateway binding, or two AWX
  jobs claim the same execution with different identities) → both proven
  pieces of evidence/bindings are returned and the deterministic
  `conflict.fail_closed` rule returns `conflicting_evidence` /
  `manual_review`.

Multiple AWX jobs/executions each yield their own evidence item and binding with
source link, job/session identity and timestamp. A failed execution remains
failed even when another later execution succeeds, so combined failure
evidence maps to `failure_detected` / `inspect_failure`.

When AWX has no matching evidence (empty `results`, HTTP 404, or only jobs
explicitly bound to other runs), AWX reports `source_states[].status:
answered_no_match`. The Gateway evidence remains in the response, and the
existing deterministic rules select `insufficient_evidence` /
`collect_missing_evidence` (`source.no_match`) when no failure is known; a
known failed execution still takes priority (`failure_detected`). A no-match is
never reported as `no_failure_detected`.

## HTTP and source-state handling

| AWX result | AWX source state | Notes |
| --- | --- | --- |
| 200 with at least one job explicitly bound to the requested run | `answered_with_match` | Evidence/bindings/uncertainties mapped as above; missing/ambiguous bindings still surface via uncertainties. |
| 200 with empty `results`, no explicit run match, or only foreign-run jobs | `answered_no_match` | No AWX evidence attached; detail says no matching job evidence. |
| 404 | `answered_no_match` | Detail reports HTTP 404; no raw body. |
| 401 | `failed` | Detail says AWX rejected the configured credentials (HTTP 401); no secret echoed. |
| 403 | `failed` | Detail says AWX refused the request (HTTP 403). |
| Other non-200 (including 3xx/5xx) | `failed` | Detail reports only the HTTP status code; response body ignored. A 404 after the first page also fails closed. |
| Network error before response | `unavailable` | Generic detail; no exception text. |
| Timeout (including between or during later pages) | `timed_out` | Generic detail; no partial page evidence. |
| Missing/invalid config | `failed` | No request is made; base URL or credentials missing/invalid. |
| 200 with invalid JSON, malformed shape, duplicate IDs or wrong field types | `failed` | Generic detail; raw response/exception text is never exposed. |
| Unsafe, malformed, repeated or run-filter-changing `next` link | `failed` | Rejected before sending credentials to the link; fixed detail, link never echoed. |
| Page/record cap exceeded or final `count` larger than retrieved records | `failed` | Incomplete-evidence detail; no partial page evidence reported as healthy. |

Baseline and supplemental inspection response bodies are streamed and capped
at a finite limit configured by `AFK_AWX_MAX_RESPONSE_BYTES` (default 1 MiB,
1048576 bytes) or `AwxConfig.max_response_bytes` /
`AwxClient(..., max_response_bytes=...)`. A declared `Content-Length` above the
cap is rejected before any body is read; chunked streams are aborted once the
cap is crossed. Oversized baseline responses fail closed as `failed` with the
fixed detail `AWX response exceeded the configured size limit.`; oversized
inspection responses fail as `malformed_response` (error envelope). Partial
bodies are never treated as healthy evidence and no raw body or credential is
exposed.

## Secret handling guarantees

- The AWX token is read only from runtime configuration and used only in the
  `Authorization` header.
- It is never placed in response bodies, contract errors, source links,
  uncertainty details, logs or exception text. Logs contain fixed event
  messages; upstream bodies and exception messages are never copied into
  results or logs.
- Base URLs containing userinfo/query/fragment are rejected to keep credentials
  out of constructed source links.
- The FastAPI Gateway inspection playbook suppresses raw probe responses, raw
  `/metrics` content, raw pod logs and intermediate facts from AWX task events
  with `no_log: true`; only its final named `fastapi_gateway` task emits
  sanitized, bounded, allowlisted output (redacted log lines and numeric
  allowlisted metrics). See the deployment notes above.
- Validator output and HTTP responses remain contract-valid; raw bodies and
  stack traces are not exposed.

## Fixtures and tests

Recorded offline fixtures live in `tests/fixtures/awx/` (single/multiple
executions with sessions, empty results, conflicting binding, ambiguous
execution binding, missing run binding, foreign run, invalid shape and
job-event fixtures for each allowlisted template:
`job_events_cluster_overview.json` for #500,
`job_events_opencode_activity.json` for #219,
`job_events_opencode_runner.json` for #303 and
`job_events_fastapi_gateway.json` for #507) and
`tests/fixtures/gateway/` (including a multi-execution fixture with matching
sessions). Tests use local fake HTTP servers on `127.0.0.1` and injected/mocked
transports; no live credentials are used.

- `tests/test_awx.py` covers runtime config, URL/link building, GET-only/auth
  behaviour, redirects not followed, status mapping, binding proof, missing /
  ambiguous / foreign bindings, malformed responses, transport failures and
  secret redaction.
- `tests/test_awx_service.py` covers combined Gateway + AWX responses through
  `POST /v1/investigations`: clean match, multiple executions with failed then
  recovered execution, no AWX match (200 empty/404/foreign), conflicting
  binding, missing/ambiguous binding, credential rejection/5xx/invalid shape,
  AWX client exceptions, runtime env configuration, gateway-only compatibility,
  repeatability, contract validation via the reusable validator and token
  redaction in responses/logs.
- `tests/test_inspection.py` covers the allowlisted Kubernetes
  `cluster_overview` template #500 tool, `AFK_AWX_CLUSTER_CONTEXT` gating,
  bounded facts, shared limits and sanitized failure envelopes using
  `tests/fixtures/awx/job_events_cluster_overview.json`.
- `tests/test_opencode_activity.py` covers the allowlisted OpenCode activity
  template #219 tool, `AFK_AWX_OPENCODE_DATABASE_PATH` gating, proven session
  binding, 50-record activity/cost summaries, shared limits and secret
  redaction using `tests/fixtures/awx/job_events_opencode_activity.json`.
- `tests/test_opencode_runner.py` covers the allowlisted OpenCode runner
  template #303 tool, proven session binding, bounded session/process facts
  with sensitive command arguments omitted, shared limits and secret redaction
  using `tests/fixtures/awx/job_events_opencode_runner.json`.
- `tests/test_fastapi_gateway.py` covers the allowlisted FastAPI Gateway
  template #507 tool, configured target gating, `/health`/`/ready`, 50-line
  redacted pod logs, `/metrics` allowlist numeric summaries, shared limits,
  sanitized failure envelopes, baseline/verdict invariance and secret redaction
  using `tests/fixtures/awx/job_events_fastapi_gateway.json`.
- `tests/test_graph.py` covers the offline API-level bounded graph loop with
  fake Gateway/AWX clients: deterministic required baseline evidence, verdict
  invariance, allowlisted supplemental AWX job-event normalization, the limits
  of 3 supplemental inspection tool launches, 180 seconds and 50 evidence
  records, partial/error statuses, credential/raw-body/exception redaction and
  model fallback.

```bash
python3 -m pytest -q
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
```

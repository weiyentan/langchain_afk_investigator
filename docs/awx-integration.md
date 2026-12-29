# AWX Read-Only Integration and Execution Bindings

Issue #3 extends the one-run investigation with read-only AWX job and execution
evidence. The service still gathers the Gateway evidence documented in
`docs/gateway-integration.md`, merges configured AWX job evidence with it as
part of the required baseline, and lets only the deterministic rule table in
`src/afk_investigator/rules.py` select `decision` and `failure_stage`. When no
explanation runtime configuration is supplied, responses include a structured
`unknown`/`not_configured` explanation state (`docs/explanations.md`); an
explanation can never change AWX-facing decisions or authorize AWX action.

Required AWX job evidence is gathered deterministically as part of the
required baseline after the Gateway execution-bindings lookup resolves the
bound AWX job IDs, regardless of whether an investigation model is configured.
AWX issues one bounded `GET` for those bound IDs and follows only validated
same-origin job-list `next` links that preserve the exact bound-job filter
within a documented page/record cap and the shared budget. Baseline collection
cannot be skipped by model choice, unavailability or failure; the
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
polls up to `MAX_JOB_POLLS` (`600`) and one bounded job-events read (the first
page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES` and
`MAX_JOB_EVENT_RECORDS`). AWX job-event JSON is normalized into existing
evidence contracts, and missing templates, malformed or unavailable event data,
timeouts and tool failures are informational or partial
(`docs/graph-investigation.md`). Supplemental
inspections never replace or alter required baseline evidence. Sanitized
supplemental result envelopes are also returned in the optional,
backward-compatible response `inspections` array.

The baseline AWX lookup is strictly read-only: it obtains bound job IDs from
the Gateway execution-bindings response (`data[].awx_job.job_id`), issues one
HTTP `GET` to the AWX job-list endpoint filtered only by `id__in`, and may
issue bounded `GET` requests to validated same-origin job-list `next` pages
that preserve that filter. It never sends an `afk_run_id` or `extra_vars__*`
filter, never follows redirects, ignores environment proxies, and has no code
path to launch, retry, cancel, edit, create or delete an AWX job, workflow,
template or any other AWX resource. Supplemental
inspections are limited to the approved read-only job templates and have no
remediation, mutation or recovery path. All four allowlisted read-only
families are implemented. Each family launches only its configured AWX template through
`POST <base>/api/v2/job_templates/<configured-template-id>/launch/`, then
reads job status (`GET <base>/api/v2/jobs/<job_id>/`) and one bounded
job-events read starting at
`GET <base>/api/v2/jobs/<job_id>/job_events/?page_size=50`; additional
same-origin `next` pages that keep the exact job-events path and only bounded
`page`/`page_size` parameters are followed up to `MAX_JOB_EVENT_PAGES` (`10`)
and `MAX_JOB_EVENT_RECORDS` (`200`) rows. Unsafe, cross-origin or malformed
next links fail closed as `malformed_response` before credentials are sent.
The fixed query and allowed extra
variables remain defined in code. Targets and IDs come from trusted runtime
configuration, never from the model. OpenCode inspections require a proven
session binding. FastAPI also requires a trusted URL, namespace and pod.
Verify that each configured template is read-only before enabling it.
Missing, invalid or duplicate IDs disable the affected families.

## Runtime configuration

| Variable | Meaning |
| --- | --- |
| `AFK_AWX_BASE_URL` | AWX API base URL supplied at runtime. Must be `http`/`https` with no userinfo, query or fragment. Trailing `/` is normalized away; an optional path prefix is preserved. |
| `AFK_AWX_TOKEN` | Bearer credential supplied at runtime. Sent only in the `Authorization` header; never returned, logged or included in errors or source links. |
| `AFK_AWX_TIMEOUT_SECONDS` | Optional positive float request timeout; defaults to 5 seconds. Invalid/non-positive values use the default. |
| `AFK_AWX_CLUSTER_CONTEXT` | Explicit configured public-cluster context for the allowlisted Kubernetes `cluster_overview` supplemental inspection (configured template). Required to expose the `cluster_overview` model tool; never supplied by the model. |
| `AFK_AWX_OPENCODE_DATABASE_PATH` | Trusted absolute database path pinned for the allowlisted OpenCode session-activity supplemental inspection (configured template). Required to expose the `opencode_activity` model tool; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_URL` | Trusted normalized `http`/`https` FastAPI Gateway target base URL with no userinfo, query or fragment, used for the allowlisted `/health`, `/ready` and `/metrics` probes (configured template). Required (with namespace and pod) to expose the `fastapi_gateway` model tool; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE` | Trusted Kubernetes namespace for the allowlisted bounded pod-log read (configured template). Required (with URL and pod) to expose `fastapi_gateway`; never supplied by the model. |
| `AFK_AWX_FASTAPI_GATEWAY_POD` | Trusted pod name for the allowlisted bounded pod-log read (configured template). Required (with URL and namespace) to expose `fastapi_gateway`; never supplied by the model. |
| `AFK_AWX_KUBERNETES_TEMPLATE_ID` | Verified read-only Kubernetes inspection template ID. |
| `AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID` | Verified read-only OpenCode activity template ID. |
| `AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID` | Verified read-only OpenCode runner template ID. |
| `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` | Verified read-only FastAPI Gateway inspection template ID. |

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
identifier disables the tool). Invalid, incomplete or missing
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

Location and credentials come only from runtime configuration. The canonical
Gateway execution-bindings lookup
(`GET <AFK_GATEWAY_BASE_URL>/api/v1/afk/executions/runs/<encoded afk_run_id>`)
is the only source of run-to-job bindings: `data[].awx_job.job_id` supplies
the bound AWX job IDs, `data[].binding_id` supplies the execution measurement
identity, and Gateway session attribution supplies the session binding.
Watcher jobs that merely carry `afk_run_id` in `extra_vars` are never derived
from AWX queries and are never treated as execution bindings.

After Gateway resolves bound job IDs, each AWX lookup issues one HTTP `GET`
filtered only by those IDs:

```http
GET <normalized AFK_AWX_BASE_URL>/api/v2/jobs/?id__in=<comma-separated percent-encoded bound job IDs>
Authorization: Bearer <AFK_AWX_TOKEN>
Accept: application/json
```

- AWX is never queried with `?afk_run_id=`, `extra_vars__*` filters or
  `search` for ULID lookup. Each bound job ID is percent-encoded as an
  `id__in` query value; no caller can supply a URL, path, header, credential
  or write verb.
- Bound job IDs are normalized to non-empty strings (numeric AWX job IDs are
  accepted), de-duplicated and capped at `MAX_JOB_RECORDS` (`50`) before any
  AWX request. More bound jobs fail closed as `failed` with an
  incomplete-evidence detail and an explicit `missing` `execution_binding`
  uncertainty. The graph performs the same `MAX_JOB_RECORDS` check before
  handing Gateway bindings to the AWX client, so an oversized binding list is
  never queried and the whole AWX source fails closed rather than truncating.
- If Gateway answered without exposing any bound AWX job IDs (including a
  Gateway no-match, or an `answered_with_match` Gateway result with empty
  execution bindings), AWX makes no HTTP request and reports
  `answered_no_match`. If the Gateway lookup failed, was unavailable or
  timed out, AWX is not queried and reports the same
  `failed`/`unavailable`/`timed_out` source state with a fixed detail that the
  lookup was skipped because the Gateway prerequisite failed.
- Redirect responses are not followed and environment proxies are ignored, so
  the bearer token cannot be forwarded to another location.
- When a page response contains a non-null `next` link, it must be an absolute
  or root-relative URL whose scheme, host and effective port match the
  normalized `AFK_AWX_BASE_URL` origin, whose path is exactly the configured
  `<base path>/api/v2/jobs/` endpoint, whose netloc has no userinfo, and whose
  query retains exactly one `id__in` equal to the comma-joined bound job IDs
  and no `afk_run_id` or `extra_vars__*` keys. Unsafe, cross-origin,
  unexpected-endpoint, malformed, repeated or bound-filter-changing next links
  fail the AWX source closed as `failed` before any credentials are sent to
  that link; rejected links are never echoed in results or logs.
- Baseline pagination is capped at `MAX_JOB_PAGES` (`10`) page requests
  (including the initial page) and `MAX_JOB_RECORDS` (`50`) raw job records
  across all pages. Exceeding either cap, or ending pagination with a reported
  `count` larger than the records retrieved, fails closed as `failed` with an
  incomplete-evidence detail; partial pages are never reported as healthy.
- The deterministic service performs Gateway binding resolution and then one
  AWX job-evidence lookup per configured investigation as required baseline
  evidence, regardless of whether an investigation model is configured or what
  the model requests. Both share the same request budget and deadline.
- Supplemental AWX inspections are separate from this baseline lookup: the
  model may request at most 3 supplemental inspection tool launches per
  investigation (allowlisted read-only AWX job templates), within the shared
  request budget, 180-second hard deadline and 50 evidence-record cap. Each
  launch is one allowlisted launch `POST`, bounded status `GET` polls up to
  `MAX_JOB_POLLS` (`600`) and one bounded job-events read (first page plus
  validated same-origin next pages up to `MAX_JOB_EVENT_PAGES` and
  `MAX_JOB_EVENT_RECORDS`). AWX job-event JSON is normalized into existing
  evidence contracts, and sanitized result envelopes are returned in the
  optional, backward-compatible response `inspections` array
  (`docs/graph-investigation.md`).
- The job-list response shape (with optional `next` pagination links) follows
  the actual AWX job wire shape, where `extra_vars` is a JSON string and
  execution/session identity is not present at the top level:

```json
{
  "count": 2,
  "next": null,
  "results": [
    {
      "id": 18040,
      "status": "successful",
      "job_template": 132,
      "extra_vars": "{\"afk_run_id\": \"01MA67RHF2B43E3TCM9EM43WRJ\", \"source_event_id\": \"event-18040\"}",
      "started": "2026-12-18T03:36:40Z",
      "finished": "2026-12-18T03:38:30Z"
    },
    {
      "id": 18042,
      "status": "successful",
      "job_template": 222,
      "extra_vars": "{\"afk_run_id\": \"01MA67RHF2B43E3TCM9EM43WRJ\", \"source_event_id\": \"event-18042\"}",
      "started": "2026-12-18T03:38:40Z",
      "finished": "2026-12-18T03:39:45Z"
    }
  ]
}
```

- The payload must be an object with a `results` list. `count` is optional; if
  present it must be a non-negative integer, and a final `count` larger than the
  total records retrieved across all pages fails closed as incomplete. `next`
  is optional; `null`/absent ends pagination and any other value must be a
  validated safe job-list link preserving `id__in`.
- Each result must be an object with a usable `id` (positive integer or
  non-empty string, normalized to a string job identifier). Missing IDs,
  non-object entries, non-list `results`, duplicate job IDs (within a page or
  across pages), wrong optional field types and non-string/malformed JSON
  `extra_vars` fail the whole AWX source closed as `failed`; raw bodies are
  never exposed.
- Every returned job `id` is verified against the Gateway binding's `job_id`.
  Only jobs whose normalized ID matches a requested Gateway-bound job ID are
  mapped; unrequested jobs (including watcher jobs that carry `afk_run_id` in
  `extra_vars`) are ignored and never treated as execution bindings.
- `extra_vars` is parsed with `json.loads` and must be a JSON object. Its
  `afk_run_id` value must be a non-blank string equal to the requested run.
  Missing/blank declares a `missing` execution-binding uncertainty; a
  different run identifier is ignored and never reassigned to the requested
  run.
- Execution identity and session attribution come from the Gateway binding,
  not from AWX top-level fields: `execution_id` is the Gateway `binding_id`,
  and `session_id` is the Gateway `external_session_id` (or a binding-level
  legacy `session_id` fallback, then the first entry of `external_session_ids`
  when no singular ID is present). AWX job records are not expected to contain
  top-level `afk_run_id`, `execution_id` or `session_id`.
- Optional `status`, `started`, `finished` and `observed_at` values must be
  strings or `null`. `observed_at` for mapped evidence uses the first valid
  RFC 3339 value among `finished`, `started`, `observed_at`; otherwise the
  injected clock's current UTC time is used (deterministic fallback).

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

The configured FastAPI Gateway template (`fastapi_gateway_inspection.yml`)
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
   repository configured on the AWX project used by the configured template.
2. Update/sync that AWX project (SCM update or project sync) so the template
   runs the new revision; no template or extra-var change is required. The configured template still launches the same read-only playbook with only the fixed
   `fastapi_gateway` query and trusted `gateway_url`, `namespace` and `pod`
   extra vars, and the adapter allowlist/template identifier remain unchanged.
3. Launch the configured template read-only against the configured trusted target and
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

For every returned job whose normalized `id` matches a Gateway-bound `job_id`
and whose parsed `extra_vars.afk_run_id` equals the requested `afk_run_id`:

| AWX data | Contract output |
| --- | --- |
| Job status | Evidence `ev-awx-job-<job_id>` with `source: awx`, job source link, `identity` `{afk_run_id, execution_id: <Gateway binding_id>}`, `observed_at` timestamp, `fact_kind: execution_status`, mapped `fact_state`/`fact_value`. |
| Job `id` and Gateway binding session | `execution_bindings[]` entry `awx-binding-<job_id>` with `status: established`, `source: awx`, `job_id`, `execution_id` equal to the Gateway `binding_id`, `session_id` from the Gateway session attribution, job source link, and the job evidence id. |

Binding proof is derived from the Gateway execution binding and verified
against the actual AWX job record. Missing, foreign, conflicting or ambiguous
bindings are never guessed or reassigned:

- Gateway binding has a job ID but no execution `binding_id` → `ambiguous`
  uncertainty, no AWX request or attached evidence/binding for that job.
- Returned job ID not present in Gateway bindings → ignored, never attached;
  watcher jobs carrying `afk_run_id` in `extra_vars` are not execution
  bindings.
- Gateway-bound job ID absent from the AWX `results` response while another
  bound job declares the requested run → `missing` `execution_binding`
  uncertainty with no attached evidence/binding, so the absent bound job fails
  closed through the deterministic uncertainty rules.
- Missing/blank `extra_vars.afk_run_id` → `missing` uncertainty, no attached
  evidence/binding.
- Different `extra_vars.afk_run_id` → ignored, never attached to the
  requested run.
- Conflicting execution association (for example Gateway reports a successful
  execution outcome while the bound AWX job status is failed, or malformed or
  duplicated bindings disagree) → both proven pieces of evidence/bindings are
  returned and the deterministic `conflict.fail_closed` rule returns
  `conflicting_evidence` / `manual_review`.
- A run may have several established execution bindings (for example a failed
  attempt with no resolved session followed by a retry with a session). OpenCode
  activity/runner proof evaluates each AWX-proven binding independently:
  individually unproven bindings (no valid session attribution, malformed or
  mismatched evidence) do not block a single proven `(execution_id, session_id)`
  target, while two or more distinct proven targets remain `ambiguous`.
  Conflicting established bindings (same execution or job with differing
  non-null job/execution/session attribution) or a baseline `conflicting`
  `execution_binding` uncertainty fail closed as `conflicting`; gateway-only,
  missing, conflicting and ambiguous proof never launches an inspection and
  never infers a session identity.

Multiple AWX jobs/executions each yield their own evidence item and binding with
source link, Gateway execution identity, Gateway session identity and
timestamp. A failed execution remains failed even when another later execution
succeeds, so combined failure evidence maps to `failure_detected` /
`inspect_failure`.

When Gateway answered without exposing any bound AWX job IDs (including a
Gateway no-match or empty execution bindings), or when AWX returns no bound job
with matching `extra_vars.afk_run_id` (empty `results`, HTTP 404, or only
foreign or unrequested jobs), AWX reports
`source_states[].status: answered_no_match`. When the Gateway prerequisite
lookup failed, was unavailable or timed out (whether the run-detail or
execution-binding request failed), AWX is not queried and reports the
corresponding `failed`/`unavailable`/`timed_out` source state with a fixed
prerequisite-failure detail instead of `answered_no_match`. The Gateway
evidence remains in the response, and the
existing deterministic rules select `insufficient_evidence` /
`collect_missing_evidence` (`source.no_match`) when no failure is known; a
known failed execution still takes priority (`failure_detected`). A no-match
is never reported as `no_failure_detected`.

## HTTP and source-state handling

| AWX result | AWX source state | Notes |
| --- | --- | --- |
| 200 with at least one Gateway-bound job declaring the requested run | `answered_with_match` | Evidence/bindings/uncertainties mapped as above; missing/ambiguous outcome or binding details still surface via uncertainties, including a `missing` `execution_binding` uncertainty for each bound job absent from AWX `results` (fail-closed). |
| Gateway answered without bound AWX job IDs (including Gateway `answered_no_match`, or Gateway `answered_with_match` with empty execution bindings) | `answered_no_match` | No AWX request is issued; detail says no matching job evidence. |
| Gateway prerequisite `failed`, `unavailable` or `timed_out` | Same status propagated | No AWX request is issued; detail says the AWX lookup was skipped because the Gateway lookup failed, was unavailable or timed out. |
| 200 with empty `results`, no matching bound job, or only foreign/unrequested jobs | `answered_no_match` | No AWX evidence attached; detail says no matching job evidence. |
| 404 | `answered_no_match` | Detail reports HTTP 404; no raw body. |
| 401 | `failed` | Detail says AWX rejected the configured credentials (HTTP 401); no secret echoed. |
| 403 | `failed` | Detail says AWX refused the request (HTTP 403). |
| Other non-200 (including 3xx/5xx) | `failed` | Detail reports only the HTTP status code; response body ignored. A 404 after the first page also fails closed. |
| Network error before response | `unavailable` | Generic detail; no exception text. |
| Timeout (including between or during later pages) | `timed_out` | Generic detail; no partial page evidence. |
| Missing/invalid config | `failed` | No request is made; base URL or credentials missing/invalid. |
| 200 with invalid JSON, malformed shape, malformed `extra_vars`, duplicate IDs or wrong field types | `failed` | Generic detail; raw response/exception text is never exposed. |
| Unsafe, malformed, repeated or bound-filter-changing `next` link | `failed` | Rejected before sending credentials to the link; fixed detail, link never echoed. |
| Page/record/bound-job cap exceeded or final `count` larger than retrieved records | `failed` | Incomplete-evidence detail; no partial page evidence reported as healthy. A bound-job cap failure also emits a `missing` `execution_binding` uncertainty. |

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

## Issue #50 investigation findings (run 01MAZ2M77H3C8TSHR534PA0TMW / job 18153)

Findings proven from code and offline fixtures:

- **Unproven OpenCode session bindings:** Gateway bindings are mapped with
  `source: "gateway"` and `ev-gw-execution-<binding_id>` evidence, while AWX
  bindings use `source: "awx"` and `ev-awx-job-<job_id>` evidence
  (`src/afk_investigator/gateway.py`, `src/afk_investigator/awx.py`). Required
  baseline collection merges Gateway bindings before AWX bindings
  (`src/afk_investigator/graph.py`), and the OpenCode activity/runner proof
  loop previously returned "not proven" on the first matching established
  binding whose linked evidence was not AWX-sourced. A merged Gateway+AWX
  baseline where AWX proved the session was therefore reported as unproven.
  The proof now considers only `source: "awx"` bindings linked to matching
  `source: "awx"` evidence for the requested run and execution: Gateway-sourced
  bindings are ignored for proof rather than poisoning it, a gateway-only
  binding remains `unavailable`/`unproven` ("not proven"), and multiple
  distinct AWX-proven sessions remain `error`/`unproven` ("ambiguous"). Foreign
  binding rejection and evidence validation remain fail-closed; no session
  binding is inferred.
- **Unavailable AWX job-event data:** supplemental job events were requested
  from `/api/v2/jobs/<job_id>/events/?page_size=50`
  (`build_job_events_url` in `src/afk_investigator/awx.py`), but AWX exposes
  the job-events subresource at `/api/v2/jobs/<job_id>/job_events/`; the
  resulting HTTP 404 mapped to `AwxInspectionError("not_found")` and an
  `unavailable` envelope warning "AWX job-event data was unavailable."
  (open blocker #37 in `docs/opencode-go-runbook.md`). The URL builder now
  requests `/api/v2/jobs/<job_id>/job_events/?page_size=50`. At the time of
  #50 events retrieval was one bounded page and `next` pagination was not
  followed; #54 adds bounded validated same-origin `next` pagination.
- **Job failure vs event failure distinction:** the warning "AWX inspection
  job did not complete successfully." was previously appended only on the
  events `not_found` branch or after successful normalization, and a
  job-status 404 was rendered with job-event warning text. The adapter now
  preserves the job-failure warning for every event-fetch error code whenever
  the terminal job status is failed/error/canceled/cancelled/timed_out and
  returns `error` when there is no normalized evidence (`partial` when there
  is). A successful job with `not_found` or unavailable events remains
  `unavailable` with the event warning; malformed event retrieval or
  normalization remains `error`/`partial` with "AWX job-event data was
  malformed."; launch and job-status lookup `not_found`/malformed failures use
  job-specific warnings ("AWX inspection job was unavailable." / "AWX
  inspection job data was malformed.") instead of job-event wording, while
  other launch/status failures keep the shared generic supplemental-inspection
  warnings.

Missing-data finding: at the time of #50 no fixture or repository file
contained run `01MAZ2M77H3C8TSHR534PA0TMW` or AWX job `18153`. Recorded live
fixtures cover only run `01MA67RHF2B43E3TCM9EM43WRJ` (bound jobs
`18040`/`18042`, watchers `18041`/`18043`; see
`tests/fixtures/awx/jobs_live_01MA67RHF2B43E3TCM9EM43WRJ.json` and
`tests/fixtures/gateway/bindings_live_01MA67RHF2B43E3TCM9EM43WRJ.json`). #53
adds sanitized, explicitly synthetic regression fixtures for run
`01MAZ2M77H3C8TSHR534PA0TMW` (see below); they are not live captures and no
fixture contains a captured live payload for AWX job `18153` or `18165`.
Local evidence therefore cannot confirm the live Gateway bindings, session IDs
or evidence for run `01MAZ2M77H3C8TSHR534PA0TMW`, nor whether AWX job `18153`
completed successfully or what HTTP status its events request returned. These
live-state observations are explicitly missing; no session binding is
inferred.

Retest status: not executed in this worktree because no deployed service,
live Gateway/AWX configuration or credentials were available and no live
network calls were made. After deployment, retest run
`01MAZ2M77H3C8TSHR534PA0TMW` through `POST /v1/investigations` and record only
contract statuses/warnings, HTTP status codes and issue states (no secrets):
OpenCode activity/runner should launch only for a single AWX-proven session,
gateway-only bindings should remain unproven, multiple distinct AWX-proven
sessions should remain ambiguous, events should request `/job_events/`, and a
failed job should retain the job-failure warning with `error`/`partial` status.
Until that retest is recorded, live inspection outcomes for the run and job
remain unobserved.

## Issue #53 investigation findings (run 01MAZ2M77H3C8TSHR534PA0TMW / job 18165)

Live-state missing-data finding: no captured Gateway or AWX payload for run
`01MAZ2M77H3C8TSHR534PA0TMW` or supplemental investigation job `18165` exists
in this repository, and this worktree had no deployed service, runtime
Gateway/AWX configuration, credentials or live network access. The live
binding rows, exact warning text, job statuses and HTTP status codes for job
`18165` therefore could not be observed or traced directly here; no live result
is claimed. The fixtures added for this run under `tests/fixtures/` are
sanitized, explicitly synthetic reproductions of the failure classes below, not
raw live records.

Code and upstream-contract findings that reject or omit otherwise valid proof:

- **Gateway stage readback rejected whole bindings responses:** the Gateway
  read schema exposes `stage` as a nullable persisted string (legacy or
  forward-compatible rows may carry a value outside the canonical vocabulary),
  but `_map_bindings_payload` raised a shape error for any non-canonical
  string, failing the entire Gateway bindings lookup and leaving both OpenCode
  inspections unproven. Canonical stages are still mapped; other string values
  now map to `null` (non-string values still fail closed as a shape error).
- **Gateway binding session/job fallback ignored:** `_map_bindings_payload`
  read only `external_session_id`/`external_session_ids` and nested
  `awx_job.job_id`, while AWX binding extraction already accepted a
  binding-level `session_id` and legacy top-level `job_id`. A binding carrying
  explicit legacy `session_id` (or top-level `job_id` when `awx_job.job_id` is
  absent) lost its session/job attribution and could never be proven. Mapping
  precedence is now `external_session_id`, then binding-level `session_id`,
  then first `external_session_ids`; top-level `job_id` is used only when the
  nested identifier is absent. Explicit fields are mapped only — no session
  identity is inferred.
- **One unproven binding blocked a proven retry binding:** proof returned
  immediately on the first established AWX binding without a valid session or
  matching evidence. A run with a failed attempt lacking a resolved session and
  a later retry with a valid AWX-proven session therefore reported both
  OpenCode inspections unproven. Each AWX binding is now validated
  independently; a single proven `(execution_id, session_id)` target is used
  when available, while no proven target still fails closed as `not proven`.
- **Over-strict execution identifier validation:** proof required the execution
  identity to match the AWX job-id pattern (alphanumeric with `_.:-`, max 64
  characters), although Gateway binding ids are opaque non-empty strings and
  the contract only requires a non-empty string. Any non-empty string execution
  id linked to matching AWX evidence is now accepted; no session or execution
  identity is guessed.
- **Conflicting bindings could still prove:** conflicting established bindings
  (same execution or job with differing non-null job/execution/session
  attribution, or a `conflicting` `execution_binding` baseline uncertainty)
  were not rejected by inspection proof. They now fail closed with an explicit
  `conflicting`/`not proven` unavailable unproven envelope and no AWX launch.
  Missing, conflicting and ambiguous bindings remain explicitly unavailable;
  gateway-only bindings stay unproven; multiple distinct proven sessions stay
  `ambiguous`.

Regression tests/fixtures: `tests/fixtures/gateway/run_01MAZ2M77H3C8TSHR534PA0TMW.json`,
`bindings_01MAZ2M77H3C8TSHR534PA0TMW_{proven,legacy,missing,ambiguous,conflicting}.json`,
`tests/fixtures/awx/jobs_01MAZ2M77H3C8TSHR534PA0TMW.json`, and the matching
`issue53` tests in `tests/test_opencode_activity.py` and
`tests/test_opencode_runner.py`, plus legacy stage/session mapping tests in
`tests/test_gateway.py`.

Retest status: not executed in this worktree (no deployed service or live
Gateway/AWX configuration available). After deployment, repeat the same
investigation for run `01MAZ2M77H3C8TSHR534PA0TMW` with `opencode_activity` and
`opencode_runner` and record only contract statuses, warnings, HTTP status
codes and issue states (no secrets or raw payloads): a single proven execution
binding should launch templates #219/#303 with the proven session, missing or
conflicting bindings should remain unavailable/unproven with no launch, and
multiple distinct proven sessions should remain ambiguous. Until that retest is
recorded, live job `18165` inspection outcomes remain unobserved.

## Issue #54 investigation findings (job 18165 / cluster_overview)

Code-level trace and confirmed contract/normalization defects:

- The supplemental inspection launch path uses only the configured read-only
  template with the fixed `query: "cluster_overview"` and trusted configured
  `cluster_context` extra vars, followed by bounded job-status polling and a
  bounded `GET /api/v2/jobs/<job_id>/job_events/?page_size=50`
  (`src/afk_investigator/awx.py`, `src/afk_investigator/inspection.py`).
- The cluster normalizer previously accepted only a top-level
  `event_data.res` object containing `query`, `cluster_context` and `facts`.
  AWX `runner_on_ok` events from standard Ansible task results (`set_fact`,
  `debug`, or a named result variable) can nest the contracted object under
  `event_data.res.ansible_facts`, `event_data.res.msg` or a named variable
  wrapper. Such events matched the task name but were rejected as a different
  or malformed scope, producing no cluster evidence and an error/unavailable
  envelope even when the AWX job succeeded. The normalizer now extracts the
  contracted object from the direct result or those standard Ansible wrappers
  and then applies the same fixed query, configured cluster-context match, fact
  allowlist and bounded coercion. It never reads `event_data.hosts.*` or
  arbitrary raw event fields.
- `fetch_job_events` accepted a bare event list while the normalizers required
  `{"results": [...]}`. The shared event-row extractor now accepts the standard
  paginated object or a bare list and still rejects other shapes as malformed.
- Only the first 50 event rows were read and a non-null `next` link was ignored,
  so a `cluster_overview` `runner_on_ok` event after the first page could never
  be normalized. `fetch_job_events` now follows validated same-origin
  job-events `next` pages within the shared budget/deadline,
  `MAX_JOB_EVENT_PAGES` (`10`) and `MAX_JOB_EVENT_RECORDS` (`200`); an unsafe,
  cross-origin or malformed `next` link fails closed as `malformed_response`
  before credentials are sent. A remaining non-null `next`, a `truncated`
  marker or a `count` larger than the retrieved rows is surfaced as
  `AWX job-event data was truncated.` with `partial`/`error` status rather than
  silently reporting clean `ok` or claiming no result.
- String fact values are trimmed of leading/trailing whitespace and newlines
  and then full-string allowlist matched, so values such as `" v1.28.3\n"`
  normalize to `v1.28.3` without relaxing the bounded value allowlist.
- Failure states remain explicit and are covered by tests: AWX terminal job
  failure (`failed`/`error`/`canceled`/`cancelled`/`timed_out`) keeps
  `AWX inspection job did not complete successfully.` and `error`/`partial`;
  event retrieval `not_found`/`unavailable`/`malformed_response` keeps its
  event-specific warning; normalization failures keep
  `AWX job-event data was malformed.` or scope/unsupported-fact warnings.
  Neither template execution nor normalization failures alter deterministic
  decisions, deadlines or the read-only template allowlist.

Missing-data finding: no captured live payload for AWX job `18165`, its
structured job events, template #500's external playbook source, or the
deployed AWX job status exists in this repository. No live AWX service,
credentials or network access were available in this worktree, so the live
job's terminal status, event payload shape and whether it was specifically
caused by template execution, event retrieval or result normalization cannot
be observed here. The defects
above are proven from source and offline tests; the representative sanitized
`tests/fixtures/awx/job_events_cluster_overview_job_18165.json` reproduces the
`ansible_facts`-nested event shape and is not a captured live payload.

Retest status: not executed in this worktree (no deployed service, live AWX
configuration or credentials, and no live network calls). After deployment,
repeat the same authenticated `POST /v1/investigations` call that requested
`cluster_overview` and record only contract statuses, warning strings, source
links and issue states (no credentials, raw events or raw logs): the
`inspections[]` entry for `cluster_overview` should be `ok` with source-linked
`awx` `inspection_result` evidence when the approved template succeeds, and
`error`/`partial`/`unavailable` with distinct job-failure, event-retrieval or
malformed/truncated warnings when it does not. Until that retest is recorded,
live job `18165` remains unobserved.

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

Recorded offline fixtures live in `tests/fixtures/awx/` and now mirror the
actual AWX job wire shape (`id`, `status`, `job_template`, JSON-string
`extra_vars`, timestamps; no top-level `afk_run_id`, `execution_id` or
`session_id`). They cover single/multiple bound executions with Gateway
sessions, conflicting status evidence, missing run binding, foreign run,
unrequested watcher jobs, invalid shape, the live run fixture
`jobs_live_01MA67RHF2B43E3TCM9EM43WRJ.json` (bound jobs 18040/18042 plus
watchers 18041/18043) and job-event fixtures for each allowlisted template
(`job_events_cluster_overview.json` for #500,
`job_events_cluster_overview_job_18165.json` as a representative sanitized
`ansible_facts`-nested cluster_overview event payload,
`job_events_opencode_activity.json` for #219,
`job_events_opencode_runner.json` for #303 and
`job_events_fastapi_gateway.json` for #507). Gateway fixtures in
`tests/fixtures/gateway/` provide the canonical binding records (including
`bindings_live_01MA67RHF2B43E3TCM9EM43WRJ.json`) plus sanitized synthetic #53
regression records for run `01MAZ2M77H3C8TSHR534PA0TMW`
(`run_01MAZ2M77H3C8TSHR534PA0TMW.json`,
`bindings_01MAZ2M77H3C8TSHR534PA0TMW_{proven,legacy,missing,ambiguous,conflicting}.json`)
and `tests/fixtures/awx/jobs_01MAZ2M77H3C8TSHR534PA0TMW.json`; these are not
live captures. Tests use local fake HTTP servers on `127.0.0.1` and
injected/mocked transports; no live credentials are used.

- `tests/test_awx.py` covers runtime config, `id__in` URL building, GET-only/auth
  behaviour with no `afk_run_id`/`extra_vars__*` filters, redirects not
  followed, status mapping, Gateway binding and job-ID verification,
  `extra_vars` run declaration, watcher-job exclusion, missing/foreign
  bindings, malformed responses, pagination safety, transport failures and
  secret redaction. A live check is gated behind `AFK_AWX_LIVE_TEST=1` plus
  valid AWX/Gateway configuration and verifies jobs 18040 and 18042 on
  `01MA67RHF2B43E3TCM9EM43WRJ` without treating watchers 18041/18043 as
  execution bindings.
- `tests/test_awx_service.py` covers combined Gateway + AWX responses through
  `POST /v1/investigations`: clean match, multiple executions with failed then
  recovered execution, no AWX match (200 empty/404/foreign), conflicting status
  evidence, unbound watcher and missing-run binding handling, credential
  rejection/5xx/invalid shape, AWX client exceptions, runtime env
  configuration, gateway-only compatibility, repeatability, contract validation
  via the reusable validator and token redaction in responses/logs.
- `tests/test_inspection.py` covers the allowlisted Kubernetes
  `cluster_overview` template #500 tool, `AFK_AWX_CLUSTER_CONTEXT` gating,
  bounded facts, shared limits and sanitized failure envelopes using
  `tests/fixtures/awx/job_events_cluster_overview.json`; it also covers
  `ansible_facts`/`msg`/named-variable nested event results, bare-list event
  payloads, bounded same-origin job-events pagination, unsafe `next` rejection,
  incomplete-event truncation, whitespace-normalized fact strings and distinct
  template-execution, event-retrieval and normalization failures using the
  representative sanitized
  `tests/fixtures/awx/job_events_cluster_overview_job_18165.json` fixture.
- `tests/test_opencode_activity.py` covers the allowlisted OpenCode activity
  template #219 tool, `AFK_AWX_OPENCODE_DATABASE_PATH` gating, proven session
  binding, 50-record activity/cost summaries, shared limits and secret
  redaction using `tests/fixtures/awx/job_events_opencode_activity.json`,
  including #53 synthetic regression fixtures for proven retry/legacy
  bindings, missing proof, ambiguous sessions, conflicting bindings and foreign
  runs.
- `tests/test_opencode_runner.py` covers the allowlisted OpenCode runner
  template #303 tool, proven session binding, bounded session/process facts
  with sensitive command arguments omitted, shared limits and secret redaction
  using `tests/fixtures/awx/job_events_opencode_runner.json`, including the
  same #53 synthetic regression cases.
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
- `tests/test_tool_constants.py` covers the shared allowlist/sanitizer
  re-exports and the diagnostics layering guard.
- `tests/test_cross_issue_integration.py` covers the combined rejection
  diagnostic and corrected `/job_events/` path.

```bash
python3 -m pytest -q
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
```

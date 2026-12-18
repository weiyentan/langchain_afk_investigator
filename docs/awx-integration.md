# AWX Read-Only Integration and Execution Bindings

Issue #3 extends the one-run investigation with read-only AWX job and execution
evidence. The service still gathers the Gateway evidence documented in
`docs/gateway-integration.md`, merges optional AWX evidence with it, and lets
only the deterministic rule table in `src/afk_investigator/rules.py` select
`decision` and `failure_stage`. When no explanation runtime configuration is
supplied, responses include a structured `unknown`/`not_configured` explanation
state (`docs/explanations.md`); an explanation can never change AWX-facing
decisions or authorize AWX action.

On the deterministic path (no investigation model configured), optional AWX
evidence is gathered eagerly alongside Gateway evidence. When an investigation
model is configured, issue #13 exposes this same AWX lookup only as the
model-selected read-only `fetch_awx_jobs` tool inside the bounded LangGraph
loop; the model may skip AWX entirely, tool calls are capped at 3 and bounded
by the shared deadline and graph hard cap, and on model failure AWX is fetched
deterministically if it was not already fetched so deterministic fields match
the baseline (`docs/graph-investigation.md`). The response `summary` is
advisory and never changes deterministic fields.

The AWX lookup is strictly read-only: each lookup issues one HTTP `GET` to a
job-list endpoint, never follows redirects, ignores environment proxies, and
has no code path to launch, retry, cancel, edit, create or delete an AWX job,
workflow, template or any other AWX resource.

## Runtime configuration

| Variable | Meaning |
| --- | --- |
| `AFK_AWX_BASE_URL` | AWX API base URL supplied at runtime. Must be `http`/`https` with no userinfo, query or fragment. Trailing `/` is normalized away; an optional path prefix is preserved. |
| `AFK_AWX_TOKEN` | Bearer credential supplied at runtime. Sent only in the `Authorization` header; never returned, logged or included in errors or source links. |
| `AFK_AWX_TIMEOUT_SECONDS` | Optional positive float request timeout; defaults to 5 seconds. Invalid/non-positive values use the default. |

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
runtime variables above.

If no AWX configuration is supplied (neither base URL nor token), AWX is not
queried and no `awx` entry is added to `source_states`; this preserves
gateway-only behaviour and issue #1/#2 tests. A partially configured or invalid
AWX configuration (for example a base URL without a token) is treated as an
explicit source failure rather than silently omitted.

## Read-only AWX request and assumed wire shape

Location and credentials come only from runtime configuration. Each lookup
issues exactly one HTTP `GET` for the requested AFK run:

```http
GET <normalized AFK_AWX_BASE_URL>/api/v2/jobs/?afk_run_id=<percent-encoded afk_run_id>
Authorization: Bearer <AFK_AWX_TOKEN>
Accept: application/json
```

- `afk_run_id` is percent-encoded as a query value. No caller can supply a URL,
  path, header, credential or write verb.
- Redirect responses are not followed and environment proxies are ignored, so
  the bearer token cannot be forwarded to another location.
- Without an investigation model the deterministic service performs one AWX
  lookup per configured investigation. With an investigation model, the
  read-only `fetch_awx_jobs` tool may perform at most 3 AWX lookups per
  investigation (one per tool call, or the deterministic fallback only when
  AWX was not already fetched).
- The assumed single-page list response shape (no pagination `next` link is
  followed in this slice) is:

```json
{
  "count": 2,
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

- The payload must be an object with a `results` list. `count` is optional and
  ignored.
- Each result must be an object with a usable `id` (positive integer or
  non-empty string, normalized to a string job identifier). Missing IDs,
  non-object entries, non-list `results`, duplicate job IDs and wrong optional
  field types fail the whole AWX source closed as `failed`; raw bodies are
  never exposed.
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
| Other non-200 (including 3xx/5xx) | `failed` | Detail reports only the HTTP status code; response body ignored. |
| Network error before response | `unavailable` | Generic detail; no exception text. |
| Timeout | `timed_out` | Generic detail. |
| Missing/invalid config | `failed` | No request is made; base URL or credentials missing/invalid. |
| 200 with invalid JSON, malformed shape, duplicate IDs or wrong field types | `failed` | Generic detail; raw response/exception text is never exposed. |

## Secret handling guarantees

- The AWX token is read only from runtime configuration and used only in the
  `Authorization` header.
- It is never placed in response bodies, contract errors, source links,
  uncertainty details, logs or exception text. Logs contain fixed event
  messages; upstream bodies and exception messages are never copied into
  results or logs.
- Base URLs containing userinfo/query/fragment are rejected to keep credentials
  out of constructed source links.
- Validator output and HTTP responses remain contract-valid; raw bodies and
  stack traces are not exposed.

## Fixtures and tests

Recorded offline fixtures live in `tests/fixtures/awx/` (single/multiple
executions with sessions, empty results, conflicting binding, ambiguous
execution binding, missing run binding, foreign run and invalid shape) and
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
- `tests/test_graph.py` covers the offline API-level bounded graph loop with a
  fake AWX tool: model-selected AWX lookup, the 3-call limit, the 50-evidence
  cap, credential/raw-body/exception redaction and deterministic AWX fallback
  on model failure.

```bash
python3 -m pytest -q
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
```

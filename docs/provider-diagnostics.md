# Provider diagnostics

The service emits bounded, structured diagnostic events for the two optional
model paths:

- `summary` — the LangGraph investigation summary model call
  (`afk_investigator.graph`)
- `explanation` — the optional explanation model call
  (`afk_investigator.explanations`)

Diagnostics are log-only operational signals. They do not change the API
response contract, deterministic decisions, read-only guarantees, the shared
request budget, provider selection/precedence, or the number of provider
requests/retries.

For offline provider selection/precedence, failure mapping and safe read-only
verification, see [`docs/provider-diagnosis.md`](provider-diagnosis.md).

## Finding the signals

Events use the standard Python logger `afk_investigator.diagnostics`. Each
event is a single-line JSON object:

```json
{"awx_inspection_launches_executed":0,"correlation_id":"0123456789abcdef0123456789abcdef","event":"provider_diagnostic","failure_category":"malformed_output","http_status":null,"operation":"summary","outcome":"failed","provider":"openrouter","rejection_reason":null,"rejection_reasons":[],"structured_output":"prompt_only","structured_output_reason":"tools_bound","tool_call_count":null,"tool_calls_accepted":0,"tool_calls_rejected":0,"tool_calls_requested":0,"tool_name":null,"tool_names":[],"validation_reasons":["findings[0].evidence_ids:unknown_evidence"]}
```

- Failed and skipped calls are logged at `WARNING`.
- Successful calls are logged at `INFO`.
- Other fixed warning messages from the existing code paths may still appear,
  but they do not contain secrets or raw provider text.

The service does not install its own logging handlers. In a standard Python
process, configure logging so the `afk_investigator.diagnostics` logger is at
`INFO` to include successful calls (failures/skips at `WARNING` are still
emitted through the default warning path):

```python
import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
```

When running under uvicorn or a container, provide an equivalent logging
configuration (for example a uvicorn `--log-config` file) with the
`afk_investigator.diagnostics` logger enabled. Filter log lines with
`"event":"provider_diagnostic"` (or logger name `afk_investigator.diagnostics`)
and parse the JSON message.

Third-party `httpx`, `httpcore` and `openai` loggers remain suppressed during
provider calls, so these project diagnostics are the intended signal rather
than raw HTTP client logs.

## Event fields

| Field | Meaning |
| --- | --- |
| `event` | Fixed marker: `provider_diagnostic`. |
| `correlation_id` | Opaque 32-character lowercase hex identifier for one investigation request. It is shared by the summary and explanation events of that request and is distinct across requests. It is not an API key or an OpenCode Go session identifier. |
| `operation` | `summary` or `explanation`. |
| `provider` | Canonical provider name (`openai`, `opencode_go`, `openrouter`) when known, otherwise `null`. Arbitrary raw provider selectors are never echoed. |
| `outcome` | `success`, `failed`, or `skipped`. |
| `failure_category` | Sanitized category for failures/skips, `null` on success. |
| `http_status` | Numeric upstream HTTP status (100–599) when available, otherwise `null`. Raw status text and response bodies are never copied. |
| `rejection_reason` | Distinct bounded reason for a summary-graph `tool_call_rejected` failure (`malformed`, `unknown_tool`, `unavailable_tool`, `invalid_arguments`, `over_budget`); `null` otherwise, including explanation output-guardrail `tool_call_rejected` events. |
| `tool_name` | Allowlisted inspection tool name involved in a summary-graph `tool_call_rejected` failure when it is one of the four known read-only tools; `null` otherwise. Arbitrary model-supplied or unknown tool names are never echoed. |
| `tool_call_count` | Number of supplemental tool calls already used in the graph loop when a summary-graph `tool_call_rejected` failure occurred (0–3); `null` otherwise. |
| `tool_calls_requested` | Cumulative number of tool-call entries returned by the summary model across all turns of the investigation, saturating at `MAX_DIAGNOSTIC_TOOL_CALL_COUNT` (4 = `MAX_SUPPLEMENTAL_CALLS` + 1) so one over-budget request remains visible while the count stays bounded; `0` when the model requested no tools. Present only on `summary` events. |
| `tool_calls_accepted` | Cumulative number of validated allowlisted tool calls accepted for supplemental inspection execution within the three-call budget (0–3); `0` when none were accepted. Present only on `summary` events. |
| `tool_calls_rejected` | Cumulative number of tool calls in rejected model turns that failed normalization, allowlist, availability, argument validation or budget checks, saturating at 4; `0` when none were rejected. Present only on `summary` events. |
| `awx_inspection_launches_executed` | Cumulative number of AWX `launch_approved_inspection_job` calls actually invoked by accepted supplemental inspections (0–3). It includes launch attempts that raise or time out after invocation, and excludes inspections that fail before launch (unavailable tool, unproven session binding, unconfigured target, missing launch method or exhausted deadline). Present only on `summary` events. |
| `tool_names` | Ordered deduplicated list of at most four allowlisted tool names observed in requested summary tool calls; unknown or arbitrary model-supplied names are omitted and never echoed; `[]` when none were observed. Present only on `summary` events. |
| `rejection_reasons` | Ordered deduplicated list of at most five safe specific rejection reason codes observed for summary tool-call rejections (`malformed`, `unknown_tool`, `unavailable_tool`, `invalid_arguments`, `over_budget`); `[]` when none were observed. Present only on `summary` events. |
| `validation_reasons` | Bounded list (at most 5, each at most 120 characters) of safe `<field path>:<reason code>` strings for summary output failures (`empty_output`, `malformed_output`, `policy_violation`, `ungrounded_output`); `null` otherwise. Examples: `findings[0].evidence_ids:unknown_evidence`, `hypotheses[1].confirmed:must_be_false`, `output:invalid_json`. Only allowlisted grammar tokens are kept; model-supplied keys, text, evidence IDs and raw payloads are never included. |
| `structured_output` | Effective summary response-format mode when known: `json_schema`, `json_object` or `prompt_only`. `null` for explanation operations and custom/scripted models. |
| `structured_output_reason` | Fixed fallback reason when the summary could not use strict `json_schema`: `provider_unsupported`, `json_schema_provider_unsupported`, `json_schema_model_unsupported` or `tools_bound`; `null` when no fallback occurred or for non-summary operations. |

Explanation events omit the six tool-call diagnostic fields (`tool_calls_*`,
`awx_inspection_launches_executed`, `tool_names`, `rejection_reasons`) because
explanations never have tools; the existing `rejection_reason`, `tool_name` and
`tool_call_count` fields remain `null` on explanation events.

### Failure categories

| Category | Meaning |
| --- | --- |
| `not_configured` | No provider is configured (or it is disabled with `none`); outcome is `skipped` and no provider request is attempted. |
| `invalid_configuration` | A provider was selected but its model, base URL, or credentials are missing/invalid; no provider request is attempted. |
| `credential_rejected` | Upstream rejected credentials/authorization (HTTP 401 or 403). |
| `rate_limited` | Upstream rate limit was exceeded (HTTP 429). |
| `provider_error` | Upstream returned another HTTP error (other 4xx or 5xx). |
| `unavailable` | Provider could not be reached (transport/connection failure). |
| `timed_out` | Model call exceeded the remaining shared request budget/timeout. |
| `deadline_exceeded` | Shared budget/deadline was already exhausted before a call was attempted; outcome is `skipped`. |
| `empty_output` | Upstream responded but returned an empty result. |
| `malformed_output` | Upstream responded but output could not be parsed/validated. For summary operations `validation_reasons` identifies the first safe failing field path/reason (for example `output:invalid_json`, `root:unexpected_field`, `findings[0]:unexpected_field`). |
| `tool_call_rejected` | Model attempted a disallowed/excessive tool call (explanations have no tools; summary tools must be available, validated and within the call limit). For summary-graph rejections `rejection_reason` distinguishes the specific rejection path. |
| `action_claim`, `decision_mismatch`, `ungrounded_output`, `policy_violation` | Output guardrail rejected model text/summary (for example an action claim, contradiction of deterministic fields, ungrounded citation, or leaked secret/echo). A finalize-guard `ungrounded_output` failure can follow an earlier `summary` success event for the same `correlation_id` (see Correlation semantics). |
| `unexpected_error` | An unclassified failure occurred; raw exception text is not logged. |

### Tool-call rejection reasons

When a summary-graph tool call is rejected (`operation: "summary"`, `failure_category: "tool_call_rejected"`), `rejection_reason` identifies the rejected path without changing the public response contract (`summary.failure.code` remains `tool_call_rejected`). Explanation-path `tool_call_rejected` events (the explanation output contained tool calls; explanations are never given tools) leave `rejection_reason`, `tool_name` and `tool_call_count` as `null`:

| Reason | Meaning |
| --- | --- |
| `malformed` | The tool call could not be normalized (for example a missing/invalid tool name, non-object arguments, or unparseable JSON arguments). |
| `unknown_tool` | The requested tool name is not one of the four allowlisted read-only inspection tools. |
| `unavailable_tool` | The requested allowlisted tool is not configured/available for this request. |
| `invalid_arguments` | The requested allowlisted tool received arguments other than the fixed allowed query or no arguments. |
| `over_budget` | The requested tool calls would exceed the shared three-call supplemental inspection limit. |

`tool_name` is emitted only for one of the four allowlisted tool names; unknown or model-supplied names are replaced with `null` so a credential-shaped name cannot leak. When the rejected call still identifies an allowlisted tool, `tool_name` reports it; for `over_budget`, it is the first allowlisted tool in the rejected batch. `tool_call_count` is the bounded count of supplemental tool calls already used before the rejected turn when the rejection occurred. Raw tool arguments, credentials, model payloads and session identifiers are never included.

### Tool-call count definitions

Summary events carry cumulative, bounded tool-call diagnostics across the
investigation's model turns so a no-tool model can be distinguished from one
whose calls were rejected or whose AWX inspections failed:

- **No-tool model:** `tool_calls_requested: 0`, `tool_calls_accepted: 0`,
  `tool_calls_rejected: 0`, `awx_inspection_launches_executed: 0`,
  `tool_names: []`, `rejection_reasons: []`.
- **Accepted calls:** `tool_calls_requested` counts entries returned by the
  model; `tool_calls_accepted` counts validated allowlisted calls scheduled
  within the three-call budget. The success event emitted for that turn already
  includes the newly accepted count, while `awx_inspection_launches_executed`
  increases once each accepted inspection actually invokes the AWX launch
  method. A later event reflects the executed launches.
- **Failed inspection:** an accepted call whose inspection fails after launch
  (for example a launch error or job-event failure) still has
  `tool_calls_accepted: 1` and `awx_inspection_launches_executed: 1`; a failure
  before launch (unproven binding, unconfigured target, deadline exhaustion or
  dispatch error before invoking AWX) leaves the launch count lower. These
  fields are informational only and do not alter deterministic decisions,
  failure stages, read-only bounds or the response contract.
- **Rejected calls:** a rejected model turn increments `tool_calls_requested`
  and `tool_calls_rejected` by the calls in that turn, adds the specific
  `rejection_reasons` code, leaves `tool_calls_accepted` unchanged, and adds
  any allowlisted requested names to `tool_names`; unknown names are omitted.
  The existing `rejection_reason`/`tool_name`/`tool_call_count` fields retain
  their per-rejection meanings above.
- **Over budget:** calls returned beyond the three-call budget are counted as
  requested and rejected (saturating at 4) while accepted calls and executed
  launches remain at most 3; `rejection_reason`/`rejection_reasons` report
  `over_budget`.

Counts and lists are cumulative and saturate/deduplicate within their documented
bounds; raw arguments, unknown names, prompts, secrets and raw AWX payloads are
never included even when calls are rejected or inspections fail.

### Summary field-level validation reasons and structured output

For summary output failures, `validation_reasons` reports safe field-level
validation findings without changing the public `summary.failure.code`.
Reasons use the bounded `<field path>:<reason code>` grammar (for example
`findings[0].evidence_ids:unknown_evidence`, `hypotheses[1].confirmed:must_be_false`,
`next_checks[0]:must_be_string_or_object`, `findings[0].text:secret_echo`,
`output:invalid_json`, `root:unexpected_field`). Model-supplied top-level or
item keys are reported only as `:unexpected_field`, never echoed. The list is
deduplicated, capped at 5 items and each item at most 120 characters; any
value that does not match the safe grammar is dropped. The field is `null`
for successes, non-summary operations and failure categories other than
`empty_output`, `malformed_output`, `policy_violation` and
`ungrounded_output`.

`structured_output` and `structured_output_reason` record how the summary
request was constrained: strict `json_schema` for supported OpenAI/OpenRouter
models, `json_object` fallbacks for legacy OpenAI models or OpenCode Go
(`json_schema_model_unsupported` / `json_schema_provider_unsupported`), and
`prompt_only` with `provider_unsupported` for unsupported providers. When
allowlisted inspection tools are bound, ChatOpenAI's strict auto-parsing path
rejects non-strict tools, so the summary request keeps tools without a
conflicting `response_format` and records `prompt_only` / `tools_bound`. These
fields are informational only; they do not alter deterministic decisions,
read-only permissions, request budgets or retry behavior.

## Interpreting common signals

- **No provider configured:** a `skipped` / `not_configured` event appears with
  `provider: null` and no upstream request is made. Check
  `AFK_INVESTIGATION_PROVIDER` + `AFK_INVESTIGATION_MODEL` for the summary path,
  or `AFK_EXPLANATION_PROVIDER` + `AFK_EXPLANATION_MODEL` for the explanation
  path, plus the matching provider environment pair.
- **Invalid configuration:** an `invalid_configuration` event identifies when
  the provider was resolved (for example `openai`) but required configuration
  was missing or invalid. No provider request is attempted.
- **401/403:** expected category `credential_rejected` with
  `http_status: 401` or `403`. Check the credential for the configured provider.
  API keys and bearer tokens never appear in diagnostics.
- **429:** expected category `rate_limited` with `http_status: 429`. The client
  is configured with no retries, so each failed call maps to one request.
- **Timeout/deadline:** `timed_out` means a call was attempted and exceeded the
  remaining budget; `deadline_exceeded` means the budget was exhausted before
  the call, so it was skipped. Both preserve the shared budget semantics.
- **Other transport/HTTP failure:** `provider_error` carries the numeric
  `http_status` when available (for example 500/503); `unavailable` indicates a
  connection/transport failure without an HTTP status; `unexpected_error`
  covers unclassified failures.
- **Malformed summary output:** inspect `validation_reasons` to identify the
  first safe failing field path and reason code, and inspect
  `structured_output` / `structured_output_reason` to see whether the request
  used strict schema constraints, JSON object mode or prompt-only fallback (for
  example `tools_bound` when allowlisted inspection tools were attached). After
  deployment, repeat the same investigation and record the live outcome as
  described in `docs/graph-investigation.md`.
- **Success:** `outcome: "success"` with `failure_category: null` means the
  provider call completed and its output passed the path's validation. For a
  summary investigation that uses tools, each successful model turn can emit a
  success event before the final summary event. After an initial summary
  success event, finalization re-validates citations against the bounded
  evidence and can emit a second `summary` event for the same `correlation_id`
  with `outcome: "failed"`, `failure_category: "ungrounded_output"`, the same
  `provider` and `http_status: null` (for example after post-cap evidence
  handling drops a referenced evidence ID).

## Correlation semantics

The service generates a new `correlation_id` per investigation request and
passes it to both the LangGraph summary path and the explanation path. Events
with the same `correlation_id` belong to the same request; different requests
get different identifiers. Standalone calls to `ExplanationGenerator.generate`
or `GraphInvestigator` generate their own identifier when no request identifier
is supplied. The identifier is opaque, bounded, and safe to include in
operational logs; it must not be confused with an OpenCode Go conversation
session header or used as a credential.

Multiple events can share the same `correlation_id` for the same `operation`.
In particular, a `summary` success event can be followed by a finalize-guard
`summary` failure event with `failure_category: "ungrounded_output"` (same
provider and `http_status: null`) when finalization re-validates citations
against bounded evidence and a referenced evidence ID is no longer present, for
example after post-cap evidence handling drops it.

## Provider selection versus OpenCode Go session headers

Provider selection is configuration only: `AFK_INVESTIGATION_PROVIDER` and
`AFK_EXPLANATION_PROVIDER` (with the matching model and provider-specific
`OPENAI_*`, `OPENCODE_GO_*`, or `OPENROUTER_*` variables). There is no automatic
provider fallback or switching.

`x-opencode-session` and the fixed application `User-Agent` are transport
behavior added by the shared transport only when the resolved provider is
`opencode_go` with valid configuration. A fresh session identifier is minted
per explanation conversation and per OpenCode Go summary investigation and
reused within that conversation/retry. Session identifiers are never logged in
diagnostic events or warning messages. Seeing a session header in a captured
HTTP request demonstrates that the OpenCode Go transport path was used for that
request; it is not provider selection configuration and does not establish why
a deployed pod selected a provider. Use the `provider` field of the diagnostic
event, together with effective provider env/config, to interpret provider
selection.

## Redaction guarantees

Diagnostic events only contain allowlisted, bounded fields. They never include:

- API keys, bearer tokens, `Authorization` values, or other credentials
- raw provider error messages, response bodies, or exception text
- generated prompts or model payloads
- raw tool-call arguments or arbitrary model-supplied tool names (only allowlisted tool names may appear in `tool_name` or `tool_names`, and only allowlisted rejection reason codes may appear in `rejection_reason` or `rejection_reasons`)
- model-supplied summary keys, text, evidence IDs or payloads (only sanitized `validation_reasons` field paths/reason codes and allowlisted `structured_output` / `structured_output_reason` enums may appear)
- OpenCode Go conversation session identifiers (`x-opencode-session`)
- full base URLs or arbitrary provider selector strings
- environment variable dumps or model names

Exceptions are reduced to a fixed `failure_category` and, when present, a
numeric HTTP status extracted from the exception/response. Invalid
correlation identifiers are replaced with a fresh opaque identifier rather than
echoed. These guarantees apply to both failed/skipped events and success
events.

## Relationship to offline provider diagnosis (#45)

Runtime provider diagnostics show what happened to summary and explanation
model calls during real requests (configuration skips, upstream HTTP status,
timeouts, and transport failures) without exposing sensitive values. Offline
provider diagnosis/configuration verification in
[`docs/provider-diagnosis.md`](provider-diagnosis.md) complements these signals
by documenting effective provider selection/precedence, failure mapping,
offline evidence status and the safe read-only operator verification procedure
before or outside a live investigation request.

## Live verification

**Status: OPEN — NOT YET OBSERVED.** Live verification of the #56 tool-call
diagnostics has not been performed: the verification environment lacked a paid
OpenRouter credential, reachable AWX job visibility and a deployed #56 build.
Nothing below is recorded; verification stays open until actually observed.

### Prerequisites (names only; values never recorded)

- Paid OpenRouter model: `AFK_INVESTIGATION_PROVIDER` (set to `openrouter`),
  `AFK_INVESTIGATION_MODEL`, `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY`.
- Read-only AWX visibility: `AFK_AWX_BASE_URL`, `AFK_AWX_TOKEN`, tool settings
  (`AFK_AWX_CLUSTER_CONTEXT`, `AFK_AWX_OPENCODE_DATABASE_PATH`,
  `AFK_AWX_FASTAPI_GATEWAY_URL`, `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE`,
  `AFK_AWX_FASTAPI_GATEWAY_POD`, `AFK_AWX_KUBERNETES_TEMPLATE_ID`,
  `AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID`, `AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID`,
  `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID`) and an authorized AWX CLI or job view.
- Deployed endpoint and Gateway context: a #56 revision with
  `afk_investigator.diagnostics` at `INFO`, `POST /v1/investigations`
  reachable (`AFK_INVESTIGATOR_HOST`, `AFK_INVESTIGATOR_PORT`,
  `AFK_API_AUTH_TOKEN` when enabled) and Gateway access
  (`AFK_GATEWAY_BASE_URL`, `AFK_GATEWAY_TOKEN`) for an `afk_run_id`.

### Procedure (all steps read-only)

1. Deploy the #56 build and confirm `provider_diagnostic` events on
   `afk_investigator.diagnostics`.
2. Repeat the prior AFK investigation with the paid OpenRouter model; record
   the sanitized summary event fields (`structured_output`,
   `structured_output_reason` and the tool-call fields).
3. Run a controlled tool-using investigation and compare
   `tool_calls_requested`, `tool_calls_accepted`, `tool_calls_rejected`,
   `awx_inspection_launches_executed`, `tool_names`, `rejection_reasons` with
   actual read-only AWX inspection jobs (counts, templates, job IDs), within 3
   calls, the 180-second graph deadline and 50 evidence records.
4. Run a safe controlled rejection case (`unknown_tool`, `invalid_arguments`,
   `unavailable_tool` or `over_budget`); record sanitized
   `rejection_reason`/`rejection_reasons`, allowlisted `tool_name` behavior
   and `tool_call_count`.
5. Record only sanitized evidence: image revision/digest presence, diagnostic
   JSON events, fixed response codes, numeric HTTP status and read-only AWX job
   IDs/templates/counts. Never record credentials, tokens, prompts, model
   payloads, raw tool arguments, unknown tool names, raw AWX payloads,
   sensitive logs or session identifiers.

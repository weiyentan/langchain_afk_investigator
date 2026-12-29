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
{"correlation_id":"0123456789abcdef0123456789abcdef","event":"provider_diagnostic","failure_category":"malformed_output","http_status":null,"operation":"summary","outcome":"failed","provider":"openrouter","rejection_reason":null,"structured_output":"prompt_only","structured_output_reason":"tools_bound","tool_call_count":null,"tool_name":null,"validation_reasons":["findings[0].evidence_ids:unknown_evidence"]}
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
| `validation_reasons` | Bounded list (at most 5, each at most 120 characters) of safe `<field path>:<reason code>` strings for summary output failures (`empty_output`, `malformed_output`, `policy_violation`, `ungrounded_output`); `null` otherwise. Examples: `findings[0].evidence_ids:unknown_evidence`, `hypotheses[1].confirmed:must_be_false`, `output:invalid_json`. Only allowlisted grammar tokens are kept; model-supplied keys, text, evidence IDs and raw payloads are never included. |
| `structured_output` | Effective summary response-format mode when known: `json_schema`, `json_object` or `prompt_only`. `null` for explanation operations and custom/scripted models. |
| `structured_output_reason` | Fixed fallback reason when the summary could not use strict `json_schema`: `provider_unsupported`, `json_schema_provider_unsupported`, `json_schema_model_unsupported` or `tools_bound`; `null` when no fallback occurred or for non-summary operations. |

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
- raw tool-call arguments or arbitrary model-supplied tool names (only allowlisted tool names may appear in `tool_name`)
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

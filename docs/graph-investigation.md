# Bounded LangGraph Investigation

> **Status:** Issue #19 implemented the deterministic required-baseline
> foundation. Issue #20 implements the first approved supplemental inspection
> slice: the fixed Kubernetes `cluster_overview` tool through read-only AWX
> template #500 with an explicitly configured public-cluster context
> (`AFK_AWX_CLUSTER_CONTEXT`), the shared result envelope, the limits of 3
> supplemental inspection tool launches, 180 seconds and 50 evidence records,
> and deterministic normalization to
> informational `inspection_result` evidence. Issue #21 adds the OpenCode
> activity family (`opencode_activity`) through read-only AWX template #219 and
> its `session_activity.yml` playbook, pinned to `AFK_AWX_OPENCODE_DATABASE_PATH`
> and a proven session binding for the requested AFK run, normalized into
> bounded activity and cost summary evidence. Issue #22 adds the OpenCode runner
> family (`opencode_runner`) through read-only AWX template #303 and its
> read-only tmux/process `runner_inspection.yml` playbook, pinned to a proven
> session binding for the requested AFK run and normalized into bounded session
> and process facts. Issue #23 adds the FastAPI Gateway family
> (`fastapi_gateway`) through the new read-only AWX template #501 and its
> `fastapi_gateway_inspection.yml` playbook, pinned to configured trusted URL,
> namespace and pod target values and normalized into health, readiness,
> redacted pod-log and allowlisted numeric metric facts. Its template identifier
> comes from trusted runtime configuration
> `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` (default approved `501`, validated to
> the approved FastAPI Gateway allowlist; invalid values leave the tool
> unexposed) and is never supplied by the model. All four allowlisted inspection
> families are implemented. Responses include an optional, backward-compatible
> `inspections` array of sanitized supplemental result envelopes. Issue #39
> wires the shared provider-aware OpenCode Go transport
> (`src/afk_investigator/transport.py`) into this LangGraph summary path so
> OpenCode Go summary requests carry the required conversation-scoped
> `x-opencode-session` header, fixed application User-Agent, API-key Bearer
> auth and canonical Go base URL; OpenAI and OpenRouter summary behavior is
> unchanged. The existing `POST /v1/investigations` endpoint and
> `{"afk_run_id": "..."}` request shape remain unchanged.

## Boundary and verdict invariance

The deterministic Python rules in `src/afk_investigator/rules.py` remain
authoritative for `decision.category`, `decision.recommended_action` and
`failure_stage`. Required baseline evidence is collected deterministically
before any model-directed work; LangGraph only requests allowlisted, narrowly
scoped, read-only supplemental AWX inspections and drafts the advisory
`summary`.

For the same baseline evidence, model availability, model failure or timeout,
or the model's choice to request or skip supplemental inspections cannot change
the official deterministic decision or failure stage. Missing, incomplete,
unavailable, timed-out or no-match required sources remain explicit source
states and uncertainties; the investigator never infers a clean outcome from
an omitted or incomplete required source. Supplemental findings remain advisory
unless a separately defined deterministic rule and evidence acquisition policy
explicitly makes them authoritative.

## Required baseline collection

Before model selection:

1. Gateway evidence is gathered with the existing read-only `GatewayClient`.
2. When AWX is configured, the existing read-only AWX job lookup and proven
   execution bindings are gathered deterministically for the requested
   `afk_run_id`, regardless of model availability, tool choice or failure. When
   AWX is not configured, baseline collection remains Gateway-only.
3. The deterministic rules evaluate the baseline evidence and produce the
   official decision and failure stage even if no model is configured or model
   generation fails, times out or is rejected.

Required collection runs under the single shared request deadline, preserving
partial evidence and explicit `unavailable`, `no match`, `timed out` and
`incomplete` source states. This supersedes the issue #13 behavior in which a
configured investigation model could choose whether to query configured AWX.
The required baseline uses the single read-only Gateway lookup and, when
configured, the single read-only AWX job lookup; no model-selected AWX baseline
tool is exposed in this slice. Missing or incomplete required results fail
closed with explicit source states or uncertainties rather than a clean outcome.

## Supplemental AWX inspections

AWX is the execution boundary for supplemental infrastructure inspection. The
model has no direct Gateway, AWX or Kubernetes API tool and cannot supply
arbitrary URLs, shell commands, target hosts, cluster contexts, namespaces or
write operations. It may request only an allowlisted read-only AWX job template
with bounded options whose trusted identifiers come from configuration or
proven bindings and earlier evidence.

Every supplemental inspection uses a shared result envelope containing:

- `status`: `ok`, `partial`, `unavailable` or `error`;
- `target`: the configured or proven target identity;
- observation time;
- bounded, source-linked `evidence`;
- `warnings`.

The deterministic baseline AWX job-list lookup is separate from supplemental
inspection: it follows only validated same-origin job-list `next` links within
the shared request budget and the `MAX_JOB_PAGES` (`10`) / `MAX_JOB_RECORDS`
(`50`) caps, and fails closed without partial evidence if a next link is unsafe
or pagination is incomplete or times out.

The AWX adapter launches only the approved read-only template, waits within the
remaining shared request budget and the 180-second hard deadline, reads
structured AWX job-event JSON, and deterministically normalizes expected task
results into the existing evidence contracts. `AwxClient.launch_approved_inspection_job`
also pins supplied extra-var values to trusted `AwxConfig` values
(`cluster_context`, `database_path`, and the FastAPI Gateway `gateway_url`,
`namespace`, `pod` and template identifier) in addition to format and allowlist
checks. Missing templates, malformed or unavailable event data, timeouts and
tool failures become informational or partial tool statuses with sanitized
warnings. A terminal inspection job failure always preserves the
`AWX inspection job did not complete successfully.` warning across event
retrieval and normalization failures and yields `error`/`partial` status. Job
launch or status lookup `not_found`/malformed failures use job-specific
warnings (`AWX inspection job was unavailable.` /
`AWX inspection job data was malformed.`) instead of job-event wording; other
launch/status failures keep the shared generic supplemental-inspection
warnings. Sanitized envelopes are
exposed to the model as `tool_results` and returned in the optional,
backward-compatible response `inspections` array.
Raw AWX payloads, credentials, sensitive command arguments, Secret data, raw
sensitive logs and exception text are never exposed or included in model input.

## Allowlisted inspection families

| Inspection family | AWX template and playbook | Bounded read-only scope | Normalized evidence |
| --- | --- | --- | --- |
| OpenCode activity | Existing template #219 and its session-activity playbook | Pin the database path; cap activity output at 50 records | Activity and cost summaries |
| OpenCode runner | Existing template #303 and its read-only tmux/process playbook | No model-provided target or command; omit sensitive command arguments | Bounded session and process facts |
| FastAPI gateway | New read-only template #501 and `fastapi_gateway_inspection.yml` playbook | Configured targets only; probe `/health` and `/ready`; collect up to 50 redacted pod-log lines; return numeric summaries only for allowlisted `/metrics` names | Health, readiness, redacted log and allowlisted metric facts |
| Kubernetes | Existing template #500 | Explicit configured cluster context and allowlisted read queries only; cap at 50 records; block Secret data, pod exec and all writes | Bounded cluster query facts |

The template numbers and read-only playbooks above are the approved allowlist.
Adding or changing an inspection requires an explicit documentation update.
The model cannot invent template IDs, add targets or pass arbitrary commands.

## Implemented inspection scope

All four allowlisted inspection families are implemented on the shared result
envelope, allowlist and limits: the Kubernetes `cluster_overview` query using
read-only template #500 against the configured public cluster was the first
implemented slice, and OpenCode activity (`opencode_activity`), OpenCode runner
(`opencode_runner`) and FastAPI Gateway (`fastapi_gateway`) follow the same
envelope, allowlist, normalization, partial and error handling, shared limits
and verdict invariance. The model cannot request arbitrary Kubernetes queries,
additional templates or any unlisted target or argument.

## Evidence normalization, identity, freshness and conflicts

Supplemental AWX job-event JSON is normalized into the existing evidence
contracts with deterministic identity, source links and bounded values; raw
JSON is never returned to the model or caller. Repeated observations use
deterministic observation identity and freshness rules so a later observation
does not silently erase an earlier fact or create a contradictory duplicate.
Changed status, contradictory observations and ambiguous or missing bindings
remain explicit. Historical failed executions remain failed even when a later
recovery execution succeeds, and a later recovery is not confused with an
earlier failure.

Identical repeated observations are deduplicated to the freshest observation.
Observation identity includes source identity and source link, so distinct AWX
job bindings remain distinct even when they report identical status and
conflicting bindings fail closed instead of collapsing to a clean outcome.
Changed status across repeated observations, contradictory observations and
duplicate evidence IDs with different content remain explicit (conflicting
duplicate IDs are deterministically disambiguated rather than silently
collapsed), and a later recovery execution remains distinct from an earlier
failed execution.

At the 50-record cap, unique evidence is retained deterministically and
decision-critical baseline evidence (failed, timed-out, in-progress,
non-established, failure-stage, malformed/unsupported, conflicting established
binding or uncertainty-referenced facts) is preserved first; if more than 50
critical records exist the result fails closed with an explicit uncertainty. It
is never silently dropped merely because supplemental evidence or non-critical
records consumed the available slots.

## Limits and per-request state

| Limit | Value |
| --- | --- |
| Supplemental inspection tool launches | At most 3 per investigation across the approved inspection families. Each launch counts once and is one allowlisted launch `POST`, bounded status `GET` polls up to `MAX_JOB_POLLS` (`600`) and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES` (`10`) and `MAX_JOB_EVENT_RECORDS` (`200`)). |
| Evidence records | At most 50 evidence records in the response. Inspection outputs are also independently capped (for example 50 activity records or redacted pod-log lines); decision-critical baseline evidence is preserved or explicit uncertainty is reported. |
| Deadline | The shared request budget (60-second default) is created once at request acceptance and never reset. Each supplemental inspection tool launch is bounded by the 180-second graph hard deadline, so the effective deadline is the smaller of the remaining shared request budget and 180 seconds; the investigation can finish earlier. |
| Per-request state | In-memory only: run ID, baseline and supplemental evidence, launch/deadline/record budgets, tool status, sanitized inspection envelopes and warnings, deterministic decision fields, the OpenCode Go conversation-scoped transport session identifier when OpenCode Go is the summary provider (never returned or logged) and the final summary. There is no checkpointer, persistent store or cross-request state. |
| Structured summary | Contract version `"1"` keeps at most 20 findings, 20 hypotheses and 20 next checks; each `text` is non-empty and at most 2000 characters. Citation validation checks only that cited IDs exist in the capped response; claim-evidence support and factual accuracy are not verified, and content remains advisory. |

## Failure handling and no-mutation boundary

Missing templates, malformed or unavailable AWX event data, timeouts and tool
errors are informational or partial results with sanitized warnings. They do
not replace baseline evidence or turn an unresolved required source into a
clean outcome. When model generation fails, is unconfigured or exceeds a limit,
the deterministic investigation is returned unchanged and the summary is
marked `unavailable` with a fixed sanitized failure. Bounded structured runtime
diagnostics for model calls (failure category, numeric upstream HTTP status
when available, and cumulative tool-call counts for requested, accepted and
rejected calls plus executed AWX inspection launches, safe allowlisted tool
names and rejection reasons) are documented in
[`docs/provider-diagnostics.md`](provider-diagnostics.md); provider
selection/precedence and safe offline diagnosis are in
[`docs/provider-diagnosis.md`](provider-diagnosis.md).

No remediation, mutation or recovery is permitted. In particular, there are no
AFK/AWX/Kubernetes writes, job retries or cancellations, launches unrelated to
an approved read-only inspection, deployments, recovery actions, arbitrary
shell/exec access, or direct model access to Gateway or Kubernetes APIs. The
`authorizes_action` field remains `false` and `advisory_only` remains `true`.

## Sanitized model input and summary guardrails

The model receives a strict allowlisted payload containing the `afk_run_id`,
normalized baseline and supplemental evidence, execution bindings, source
states, uncertainties, tool status/warnings and available allowlisted tool
metadata. Source links remain available. The model never receives credentials,
bearer headers, raw upstream or AWX event bodies, raw sensitive logs, Secret
data, sensitive command arguments or exception text.

Summary output is advisory: findings cite evidence IDs present in the capped
response, hypotheses are explicitly `confirmed: false`, and next checks are
read-only. Citation checking is referential only: finalization re-checks
findings after cap handling and rejects unknown or dropped citations as
`ungrounded_output`, and the existing guardrails continue to reject
credentials or secrets, action claims, malformed output, decision mismatches
and unavailable summaries with fixed sanitized failure details.

The service does not verify that cited evidence actually supports, entails or
contradicts the finding text, does not check that hypotheses or next checks
follow from the evidence, and does not fact-check narrative claims. A
fabricated or contradicted claim that cites a real evidence ID can therefore
appear in an `ok` advisory summary. This limitation is intentional: summary
output is never an input to deterministic rules, so fabricated claims cannot
change `decision.category`, `decision.recommended_action`, `failure_stage`,
evidence, bindings, source states or uncertainty/conflict outcomes. Operators
should verify summary claims against the cited evidence before relying on
them.

## API entry point and contract compatibility

`POST /v1/investigations` and the `{"afk_run_id": "..."}` request remain the
only entry point and input. The contract-1.1 response continues to carry the
deterministic decision fields, evidence, bindings, source states, uncertainties,
versioned `summary` and optional `explanation`, and may include an optional,
backward-compatible `inspections` array of sanitized supplemental result
envelopes (`status`, `target`, `observed_at`, `evidence`, `warnings`).
Supplemental inspection results are normalized into the existing evidence
contracts rather than exposed as raw AWX payloads. The `inspections` array is
informational and never changes deterministic decision or failure-stage
evaluation or existing contract 1.0/1.1 compatibility; responses omitting it
remain valid. The schema version changes only if the implementation requires a
backward-compatible addition; existing callers must stay compatible or an
explicit migration must be documented.

## Configuration and test seams

Existing Gateway and AWX runtime configuration, model provider configuration
and `create_app(...)` test seams remain the basis for the implementation.
Allowlisted templates, targets, cluster contexts, database paths and the
FastAPI Gateway template identifier (`AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID`,
default approved `501`) come from trusted runtime configuration or proven
bindings, never from model input. `create_app(...)` accepts
`fastapi_gateway_template_id=` with the matching `AwxConfig` field.
Offline tests use scripted models and fake Gateway/AWX clients and fixture AWX
job-event JSON; live AWX launches are not part of normal CI.

## OpenCode Go summary transport and conversation sessions

OpenCode Go is an explicit opt-in provider for the bounded LangGraph summary,
enabled independently through `AFK_INVESTIGATION_PROVIDER=opencode_go` (or the
`opencode` alias), `AFK_INVESTIGATION_MODEL`, `OPENCODE_GO_API_KEY` and an
optional `OPENCODE_GO_BASE_URL`. No additional configuration mechanism or
runtime policy gate is added, and explanation variables do not enable the
summary model. When `OPENCODE_GO_BASE_URL` is absent the summary path uses the
documented canonical Go base URL
`https://opencode.ai/inference/go/openai/v1`; an explicitly configured value
keeps its override semantics for local stubs and equivalent
OpenAI-compatible proxies. Missing or invalid model, base URL or API-key
configuration still yields a bounded `invalid_configuration` summary result
while the deterministic investigation is returned unchanged.

The summary path reuses the shared transport request builder and helpers in
`src/afk_investigator/transport.py` rather than reimplementing provider logic;
the shared provider resolver owns provider validation and the canonical Go base
URL default for both model paths. For `opencode_go`, every summary Chat
Completions request:

- authenticates with `Authorization: Bearer <OPENCODE_GO_API_KEY>` using the
  configured OpenCode Go API key;
- sends `x-opencode-session` with one stable opaque session identifier
  (32-character lowercase hexadecimal UUID4) generated once per summary
  conversation - one bounded LangGraph investigation - and reused across all
  model turns and retries within that investigation;
- sends the fixed application `User-Agent`
  `langchain-afk-investigator/<version>` derived from the installed package
  version rather than the generic OpenAI SDK or HTTP-library User-Agent;
- targets the canonical Go base URL above, resolving Chat Completions to
  `/inference/go/openai/v1/chat/completions` unless `OPENCODE_GO_BASE_URL`
  overrides it.

Summary and explanation conversations for the same investigation receive
distinct session IDs, separate investigations never share an ID, and the ID is
never a global constant. Session IDs are opaque and contain no credentials or
personal data. API keys, base URLs, raw provider errors and session values are
never returned in responses or written to logs; provider failures and timeouts
map to fixed sanitized summary failures, and summary output that echoes a
configured credential or the conversation session is rejected as a policy
violation. OpenAI and OpenRouter summary requests receive no OpenCode Go
headers and keep their existing behavior; no conversation session identifier is
minted for them or for a summary model without a valid OpenCode Go
configuration. OpenCode Go is for the
subscriber's internal use and subject to OpenCode abuse monitoring and
enforcement; see
`docs/explanations.md#opencode-go-client-requirements-and-deployment-terms`
for deployment terms. OAuth/browser login, Codex SDK integration and
ChatGPT/Codex subscription auth are out of scope. Operator enablement, secure
key handling and gated live verification are in `docs/opencode-go-runbook.md`.

## Kubernetes implementation notes

- The Kubernetes family exposes only the model-selectable tool
  `cluster_overview`, available when AWX and a valid configured public-cluster
  context are present. The model may pass `{}`
  or `{"query": "cluster_overview"}`; any other tool, template, target,
  query, namespace, command, context or write argument is rejected before any
  AWX launch. The model never supplies URLs, template IDs, credentials or
  cluster contexts.
- The AWX adapter launches only approved read-only template #500, polls job
  status, and reads bounded job-events pages (first page plus validated
  same-origin `next` pages up to `MAX_JOB_EVENT_PAGES` and
  `MAX_JOB_EVENT_RECORDS`) within the smaller of the remaining shared request
  budget and the graph hard deadline. The normalizer accepts the direct
  `event_data.res` contract object or the standard Ansible `ansible_facts`,
  `msg` and named-variable wrappers, requires the fixed query and configured
  cluster context to match, and accepts either a paginated `results` payload
  or a bare event list. Incomplete pagination is surfaced as truncated rather
  than clean. Missing templates, malformed or unavailable events, timeouts and
  tool failures become sanitized `ok`/`partial`/`unavailable`/`error`
  envelopes with distinct job-execution, event-retrieval and normalization
  warnings.
- Normalized task facts become source-linked `awx` `inspection_result`
  evidence records (a backward-compatible contract 1.1 addition). Rules ignore
  this informational kind for deterministic decisions and failure stages.
  Envelopes are exposed to the model as `tool_results`, kept on
  `GraphInvestigationResult.inspections` and returned in the optional,
  backward-compatible response `inspections` array; raw AWX payloads, stdout,
  credentials and exception text are never exposed.

## OpenCode activity implementation notes

- The allowlisted tool `opencode_activity` is exposed only when AWX is
  configured with a valid trusted absolute `AFK_AWX_OPENCODE_DATABASE_PATH`.
  The model may pass `{}` or `{"query": "opencode_activity"}`; any template,
  playbook, database path, session, target, command or write argument is
  rejected before any AWX launch.
- The adapter requires an established AWX-sourced execution binding for the
  requested `afk_run_id` whose referenced baseline AWX evidence matches the
  binding's execution identity and that identifies exactly one proven session.
  Gateway-sourced bindings merged into the baseline are ignored for proof
  rather than poisoning it, so a gateway-only binding remains not proven.
  Each AWX-sourced binding is validated independently: individually unproven
  bindings (for example a failed attempt without a resolved session) do not
  block a single proven execution binding, while multiple distinct
  AWX-proven sessions remain an explicit ambiguous error. Conflicting
  established bindings or a baseline conflicting `execution_binding`
  uncertainty fail closed as conflicting; missing, ambiguous or foreign
  bindings are rejected with a sanitized envelope warning and no AWX launch.
- Only template #219 with the fixed `query`, configured `database_path` and
  proven `session_id` extra vars is launched, within the shared limit of 3
  supplemental inspection tool launches, 180-second graph hard deadline and
  50-record response cap. Forced task results are matched on query, database
  path and session.
- Activity records are normalized using an allowlist of bounded scalar fields
  (kind, role, tool, status, model and numeric token/duration/cost metrics);
  sensitive command arguments, raw logs/content, stdout and credentials are
  ignored. Output is capped at 50 activity records and total inspection evidence
  at 50 records, with deterministic activity and cost summary evidence records
  and AWX source links. Rules ignore informational `inspection_result` evidence.
- Tests use the offline API-level graph harness with scripted models, fake AWX
  clients and `tests/fixtures/awx/job_events_opencode_activity.json`.

## OpenCode runner implementation notes

- The allowlisted tool `opencode_runner` is exposed whenever AWX supplemental
  inspection is configured (client and valid base URL). The model may pass `{}`
  or `{"query": "opencode_runner"}`; any template, playbook, target, session,
  process ID, command, flag or write argument is rejected before any AWX launch.
- The adapter requires an established AWX-sourced execution binding for the
  requested `afk_run_id` whose referenced baseline AWX evidence matches the
  binding's execution identity and that identifies exactly one proven session.
  Gateway-sourced bindings merged into the baseline are ignored for proof
  rather than poisoning it, so a gateway-only binding remains not proven.
  Each AWX-sourced binding is validated independently: individually unproven
  bindings (for example a failed attempt without a resolved session) do not
  block a single proven execution binding, while multiple distinct
  AWX-proven sessions remain an explicit ambiguous error. Conflicting
  established bindings or a baseline conflicting `execution_binding`
  uncertainty fail closed as conflicting; missing, ambiguous or foreign
  bindings are rejected with a sanitized envelope warning and no AWX launch.
- Only template #303 with the fixed `query` and proven `session_id` extra vars
  is launched, within the shared limit of 3 supplemental inspection tool
  launches, 180-second graph hard deadline and 50-record response cap. Forced
  task results are matched on query and session.
- Session and process records are normalized using allowlists of bounded scalar
  fields (session name/status/state/attached/window/panel/client counts; process
  name/status/state/PID/CPU/memory/RSS/threads/parent/elapsed metrics).
  Sensitive command arguments, command lines, environments, working
  directories, raw logs, stdout, credentials and raw event bodies are ignored.
  Output is capped at 50 session/process records and total inspection evidence
  at 50 records, with deterministic runner summary evidence and AWX source
  links. Rules ignore informational `inspection_result` evidence.
- Tests use the offline API-level graph harness with scripted models, fake AWX
  clients and `tests/fixtures/awx/job_events_opencode_runner.json`.

## FastAPI Gateway implementation notes

- The allowlisted tool `fastapi_gateway` is exposed only when AWX supplemental
  inspection is configured with valid trusted
  `AFK_AWX_FASTAPI_GATEWAY_URL`, `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE` and
  `AFK_AWX_FASTAPI_GATEWAY_POD` target values and a valid trusted template
  identifier from `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` (default approved
  `501`; an explicitly set value must be a positive integer in the FastAPI
  Gateway approved allowlist, currently `501`, otherwise the tool is left
  unexposed/fail-closed). The template identifier and target values come only
  from trusted runtime configuration; the adapter and AWX launch use only
  those trusted configured values, and they are never supplied by the model.
  The model may pass `{}` or
  `{"query": "fastapi_gateway"}`; any template, playbook, host, URL, namespace,
  pod, command, metric name, target or write argument is rejected before any
  AWX launch.
- Only the configured approved template (currently #501) with the fixed
  `query`, trusted `gateway_url`, `namespace` and `pod` extra vars is launched,
  within the shared limit of 3 supplemental inspection tool launches,
  180-second graph hard deadline and 50-record response cap.
  `AwxClient.launch_approved_inspection_job` pins supplied extra-var values to
  the trusted `AwxConfig` values in addition to format and allowlist checks.
  Forced task results must match the configured target scope, `query` and
  `pod`.
- Health and readiness facts come only from the configured `/health` and
  `/ready` probe results. Pod logs are bounded to 50 redacted lines (sensitive
  lines replaced with `[REDACTED]`, control characters stripped and line length
  bounded); stdout, raw event bodies and raw sensitive logs are never read.
  Only numeric summaries for the approved `/metrics` allowlist are emitted;
  non-allowlisted metrics, non-numeric values and raw exposition payloads are
  omitted or rejected. Output is normalized into source-linked `awx`
  `inspection_result` evidence capped by the shared 50-record response cap.
  Rules ignore informational `inspection_result` evidence. Missing templates,
  malformed/unavailable event data, timeouts and tool failures use the shared
  sanitized informational/partial envelope and never alter baseline evidence,
  deterministic decisions or failure stages.
- Tests use the offline API-level graph harness with scripted models, fake AWX
  clients and `tests/fixtures/awx/job_events_fastapi_gateway.json`.

## Issue #50 investigation findings

Baseline collection merges Gateway bindings before AWX bindings in the graph,
so OpenCode activity/runner session-binding proof now considers only
AWX-sourced bindings linked to AWX-sourced evidence for the requested run and
execution (gateway-only bindings remain unproven; multiple distinct AWX-proven
sessions remain ambiguous). Supplemental inspection events now request the
`/job_events/` subresource, and terminal job failures retain the job-failure
warning across event-fetch errors while `not_found` and `malformed_response`
launch/status lookup failures use job-specific warnings; other launch/status
failures keep the shared generic supplemental-inspection warnings.

See [docs/awx-integration.md — Issue #50 investigation findings](awx-integration.md#issue-50-investigation-findings-run-01maz2m77h3c8tshr534pa0tmw--job-18153)
for the canonical detailed findings, missing-data note and post-deployment
retest checklist.

## Issue #52 structured summary reliability

The deployed OpenRouter Gemini Flash Lite integration returned
`malformed_output` for the structured summary while the narrative explanation
succeeded.  The public failure code was accurate but collapsed every shape,
type, citation or policy rejection into one sanitized code without a field
path.  Issue #52 makes the summary path more reliable and diagnosable without
changing the public failure codes, deterministic decisions, read-only
permissions or API response schema.

### Best-effort schema-constrained output

When the summary request has no bound inspection tools, the adapter applies a
provider-appropriate OpenAI-compatible `response_format`:

| Provider | Effective mode | Fallback reason |
| --- | --- | --- |
| `openai` (modern models) | strict `json_schema` (`investigation_summary`) | none |
| `openai` legacy (`gpt-3*`, `gpt-4`, `gpt-4-*`) | `json_object` | `json_schema_model_unsupported` |
| `openrouter` (including Gemini Flash Lite) | strict `json_schema` (`investigation_summary`) | none; legacy OpenAI slugs use `json_object` with `json_schema_model_unsupported` |
| `opencode_go` | `json_object` | `json_schema_provider_unsupported` |
| other/none/custom | `prompt_only` | `provider_unsupported` (or `null` for custom scripted models) |

The strict schema requires `findings`, `hypotheses` and `next_checks`, forbids
additional object properties, and fixes `hypotheses[].confirmed` to `false`.
It does not relax server-side validation: `_parse_summary` remains
authoritative for item/text limits, duplicate or unavailable evidence
references and content-policy checks.

When allowlisted inspection tools are bound, the request keeps the tool
metadata and does **not** combine it with `response_format`: ChatOpenAI routes
any `response_format` request through the OpenAI SDK strict auto-parsing path,
which rejects the non-strict allowlisted inspection tools (their approved
arguments are optional), and forcing a schema alongside tools can break
tool-call responses.  Tool-bound turns therefore use `prompt_only` and record
the bounded fallback reason `tools_bound` in the summary diagnostic event.
Fake/offline and custom models are unaffected and never require provider
support.

### Parsing and field-level validation reasons

Summary parsing still fails closed on ambiguous or invalid output, but now
normalizes a single fenced JSON block (` ``` ` or `~~~`, optionally surrounded
by prose), a BOM, or one JSON object embedded in introductory prose before
strict `json.loads`.  Multiple blocks/objects, arrays, unknown top-level keys
and invalid JSON are rejected as before.

Every `_parse_summary` rejection now carries one safe structured reason using a
bounded `<field path>:<reason code>` grammar, for example:

- `output:invalid_json`, `output:not_object`, `output:empty`
- `root:unexpected_field` (model-supplied key names are never echoed)
- `findings[0]:unexpected_field`, `findings[0].text:too_long`
- `findings[0].evidence_ids:unknown_evidence`, `...:duplicate`,
  `...:must_be_non_empty_list`
- `hypotheses[1].confirmed:must_be_false`,
  `next_checks[0]:must_be_string_or_object`
- `findings[0].text:secret_echo`, `...:forbidden_marker`, `...:action_claim`

The public summary failure codes remain `empty_output`, `malformed_output`,
`policy_violation` and `ungrounded_output`; finalization still re-checks
citations and emits `ungrounded_output` with the same safe field reason when
post-cap handling drops a cited evidence ID.  Reasons are propagated to the
existing summary provider diagnostic event as a bounded allowlisted
`validation_reasons` list (at most 5 items, each at most 120 characters),
alongside `structured_output` and `structured_output_reason`.  Raw prompts,
model payloads, model-supplied keys/evidence IDs, credentials and session
identifiers are never included.  See
[`docs/provider-diagnostics.md`](provider-diagnostics.md) for the event fields
and sanitizer rules.

### Post-deployment retest requirement

The live provider path cannot be exercised from the offline implementation
worktree.  After deployment, repeat the same investigation against the
deployed OpenRouter Gemini Flash Lite integration and record the live outcome:

- Confirm the response `summary.status` is `ok` (or, if still failing, the
  fixed failure code and bounded `validation_reasons` for the failing field).
- Inspect the `afk_investigator.diagnostics` summary event for
  `structured_output` / `structured_output_reason` (for example `json_schema`
  on a tool-free request, or `prompt_only` / `tools_bound` when allowlisted
  inspection tools are attached) and confirm no raw model payload, prompt,
  credential or session value appears in logs.
- Inspect the same summary event's bounded `tool_calls_requested`,
  `tool_calls_accepted`, `tool_calls_rejected`,
  `awx_inspection_launches_executed`, `tool_names` and `rejection_reasons`
  fields to distinguish a model that requested no tools from rejected calls
  or failed inspections. Definitions and saturation bounds are in
  [`docs/provider-diagnostics.md`](provider-diagnostics.md#tool-call-count-definitions).
- Confirm deterministic `decision`, `failure_stage`, evidence, bindings, source
  states, uncertainties and read-only permissions are unchanged by the summary
  outcome.

## Issue #53 investigation findings

Issue #53 records the follow-up trace for run
`01MAZ2M77H3C8TSHR534PA0TMW` / supplemental job `18165` in the canonical
[Issue #53 findings section](awx-integration.md#issue-53-investigation-findings-run-01maz2m77h3c8tshr534pa0tmw--job-18165):
legacy/non-canonical Gateway `stage` readback no longer fails the entire
bindings lookup (maps to `null`), explicit binding-level legacy `session_id`
and top-level `job_id` fallbacks are mapped without inference, proof validates
each AWX binding independently so one unproven failed-attempt binding cannot
block a single proven retry binding, execution ids are validated as non-empty
opaque strings, and conflicting bindings fail closed as `conflicting`. Missing,
ambiguous and foreign bindings remain unavailable with no launch. Live records
for the run/job and post-deployment retest remain unobserved in this worktree.

## Issue #54 investigation findings

The Kubernetes `cluster_overview` normalizer now recovers contracted result
objects from standard AWX `runner_on_ok` `event_data.res` wrappers
(`ansible_facts`, `msg` and named result variables), accepts bare-list event
payloads, trims outer whitespace from allowlisted string fact values, and
distinguishes incomplete/truncated job-events pages from clean `ok` results.
Job-events retrieval follows bounded same-origin validated `next` pages
(`MAX_JOB_EVENT_PAGES` / `MAX_JOB_EVENT_RECORDS`) so a result event beyond the
first 50 rows is not lost; unsafe or malformed links fail closed. Template
execution failure, event retrieval failure and normalization failure keep
distinct sanitized warnings and statuses.

Missing data: no live AWX job `18165` status, structured events or external
template #500 playbook exists in this repository or was reachable from this
worktree; live job 18165 remains unobserved and was not fabricated.

See [docs/awx-integration.md — Issue #54 investigation findings](awx-integration.md#issue-54-investigation-findings-job-18165--cluster_overview)
for the canonical code trace, confirmed defects, missing-data note and
post-deployment retest checklist.

## Required test coverage

The implementation must add or update offline API-level graph tests covering:

- deterministic required Gateway and configured AWX evidence collection,
  including explicit missing/partial/timeout/unavailable states and no false
  clean result;
- verdict invariance for the same baseline evidence when the model requests
  AWX, summarizes immediately, fails, is unconfigured or times out;
- AWX job-event normalization into the existing evidence contracts, citation
  validity, redaction and the shared result envelope statuses;
- changed status across repeated observations, duplicate or contradictory
  observations, failed-then-recovered executions, missing or ambiguous bindings
  and cap handling that preserves decision-critical evidence or fails closed;
- the limit of 3 supplemental inspection tool launches (each launch is one
  launch `POST`, bounded status polls up to `MAX_JOB_POLLS` and one bounded
  job-events read (first page plus validated same-origin `next` pages up to
  `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`)), 180-second hard deadline, shared request budget and
  50-record cap, plus tool failures and partial/informational status;
- Issue #52 summary reliability: provider-to-summary valid and malformed
  responses (including fenced/prose JSON), bounded field-level validation
  reasons and redaction, supported versus fallback structured-output modes and
  tool-bound fallback, unchanged deterministic fields and API compatibility;
- OpenCode Go summary transport through the local OpenAI-compatible stub:
  `x-opencode-session`, fixed application User-Agent, API-key Bearer auth,
  canonical Go base URL default and override semantics, one stable opaque
  session across summary turns/retries, distinct summary/explanation/
  investigation sessions, unchanged OpenAI/OpenRouter headers with no session
  minted for non-Go or summary paths without a valid OpenCode Go configuration,
  redaction of
  keys/base URLs/raw provider errors/session values on failures and timeouts,
  and echoed credential/session guardrail rejection;
- the unchanged request entry point, read-only allowlist and absence of any
  remediation or mutation path.

# LangChain Explanations and Model Fallback

Issue #5 adds an optional, agent-facing explanation generated through LangChain
from the same source-linked evidence, uncertainty, failure stage and
deterministic decision that the investigation already returns. The model
explains only: it cannot choose or change `decision.category`,
`decision.recommended_action`, `failure_stage`, evidence, source states or
uncertainties, cannot authorize action and has no tools or write access.

The bounded LangGraph investigation model introduced in issue #13 is separate:
it reuses the same provider normalization and runtime base URL/API key patterns
but is configured independently through `AFK_INVESTIGATION_PROVIDER` and
`AFK_INVESTIGATION_MODEL`. Required baseline Gateway and configured AWX
evidence is gathered deterministically before it runs; the model may request
only allowlisted, narrowly scoped, read-only supplemental AWX job templates
while drafting the advisory `summary` (`docs/graph-investigation.md`).

The deterministic response is computed and validated first. The explanation is
attached afterwards to the contract's optional `explanation` slot; API responses
always include a structured explanation state (either generated text or a
failure/unknown fallback). If the model is unconfigured, invalid, unavailable,
rejects credentials, is rate limited, errors, returns empty/malformed output,
emits a mismatching category/action, attempts tool calls, claims an action was
taken or has no remaining shared request budget, the investigation still returns
contract-valid evidence and deterministic decisions with a structured
explanation failure or unknown state.

## Runtime configuration

Provider location, model and credentials come only from runtime environment
variables or an explicitly supplied `ExplanationConfig`. None are committed,
hardcoded or included in logs. Only the canonical provider name and model
identifier are returned in an explanation result; provider base URLs and API
keys are never returned or logged (third-party HTTP client logging is
suppressed while the model is called).

| Variable | Meaning |
| --- | --- |
| `AFK_EXPLANATION_PROVIDER` | Explicit provider selector: `openai`, `opencode_go`, `openrouter` or `none`. |
| `AFK_EXPLANATION_MODEL` | Model identifier supplied at runtime. Required when a provider is selected. |
| `OPENAI_BASE_URL` | OpenAI-compatible API base URL (`http`/`https`, no userinfo, query or fragment). Required for `openai`. |
| `OPENAI_API_KEY` | OpenAI runtime API key. Never committed, returned or logged. |
| `OPENCODE_GO_BASE_URL` | OpenCode Go API base URL. Optional: defaults to the canonical Go base URL `https://opencode.ai/inference/go/openai/v1`; an explicit value overrides it for local stubs or equivalent OpenAI-compatible proxies. |
| `OPENCODE_GO_API_KEY` | OpenCode Go runtime API key. Never committed, returned or logged. |
| `OPENROUTER_BASE_URL` | OpenRouter API base URL. Required for `openrouter`. |
| `OPENROUTER_API_KEY` | OpenRouter runtime API key. Never committed, returned or logged. |

Tests and embedders can pass `create_app(explanation_config=ExplanationConfig(...))`
or inject a generator with `create_app(explanation_generator=...)`.
`ExplanationConfig.from_env()` reads the variables above. The API key is
excluded from the config's `repr`.

The bounded LangGraph investigation model uses the same provider normalization,
provider `*_BASE_URL`/`*_API_KEY` runtime variables, shared provider-aware
transport (`src/afk_investigator/transport.py`), OpenCode Go request headers
and conversation-session semantics, and transport-log suppression, but is
enabled independently by `AFK_INVESTIGATION_PROVIDER` and
`AFK_INVESTIGATION_MODEL` (see `docs/graph-investigation.md`). Both model paths
build their `ChatOpenAI` client through the shared transport request builder,
and the shared provider resolver owns provider validation and the canonical
OpenCode Go base URL default. Explanation variables do not enable the graph
model, and investigation variables do not enable explanation generation.

When none of the explanation environment variables are present and no
explanation config/generator is supplied, no explanation model or provider call
is made and the response includes a structured `unknown`/`not_configured`
explanation state with the deterministic fields and evidence intact. A
separately configured bounded graph investigation model may still call its
provider (`docs/graph-investigation.md`). Supplying any explanation variable
enables provider resolution: an explicit `none`, a missing provider or missing
model/base URL/API key produces a structured `unknown`/`failed` explanation
state rather than failing the investigation.

## OpenCode Go client requirements and deployment terms

OpenCode Go is an explicit opt-in provider: it is selected only through the
existing `AFK_EXPLANATION_PROVIDER=opencode_go` (or the `opencode` alias)
runtime setting for explanations and `AFK_INVESTIGATION_PROVIDER=opencode_go`
(or the `opencode` alias) for the bounded LangGraph summary. No additional
configuration mechanism or runtime policy gate is added. The shared
provider-aware transport helpers live in `src/afk_investigator/transport.py`
and are reused by both the explanation path and the LangGraph summary path.

When `opencode_go` is selected, every explanation and LangGraph summary Chat
Completions request:

- authenticates with `Authorization: Bearer <OPENCODE_GO_API_KEY>` using the
  configured OpenCode Go API key;
- sends `x-opencode-session` with a fresh, opaque, random session identifier
  (a 32-character lowercase hexadecimal UUID4 value) generated once per model
  conversation and scoped to that conversation. An explanation conversation is
  one explanation generation request and its retries; a summary conversation
  is one bounded LangGraph investigation across its model turns and retries.
  All turns and retries within one conversation reuse the same value, while
  summary and explanation conversations for the same investigation receive
  different values, separate investigations or explanation requests never
  share a value, and it is never a global constant. The value contains no
  credentials or personal data; it is never returned in responses or written
  to logs;
- sends the fixed application `User-Agent`
  `langchain-afk-investigator/<version>` derived from the installed package
  version, rather than the generic OpenAI SDK or HTTP-library User-Agent;
- targets the canonical Go OpenAI-compatible base URL
  `https://opencode.ai/inference/go/openai/v1`, resolving Chat Completions to
  `https://opencode.ai/inference/go/openai/v1/chat/completions`.
  `OPENCODE_GO_BASE_URL` keeps its override semantics for local stubs and
  equivalent OpenAI-compatible proxies, and missing base URL configuration
  defaults to the canonical Go URL. Missing or invalid model, base URL or API
  key configuration still produces a bounded, schema-valid structured
  explanation or summary failure, and provider failures/timeouts keep their
  fixed sanitized details with API keys, base URLs, raw provider errors and
  session values redacted from responses and logs.

OpenAI and OpenRouter explanation and summary requests are unchanged: they
receive no `x-opencode-session` header, no conversation session identifier is
minted for them (or for summary models without a valid OpenCode Go
configuration), and they keep their existing SDK/HTTP headers and behavior.

OpenCode Go's terms and client contract are the deployment owner's
responsibility before enabling this provider:

- OpenCode Go is for the subscriber's internal use only; resale and
  sublicensing are not permitted. The owner should confirm the deployment's
  traffic qualifies before routing investigations through it.
- OpenCode applies abuse monitoring to OpenCode Go traffic and may enforce
  limits or suspend accounts for non-compliant or abusive client behavior;
  requests therefore carry the required per-conversation session header and
  application User-Agent above.
- Sharing OpenCode Go accounts, API keys or credentials with third parties
  without OpenCode's written approval is prohibited. Credentials remain
  runtime-only environment configuration and are never committed, returned or
  logged.
- Only the documented API-key plus required-header client contract is
  implemented here; OAuth/browser login, ChatGPT/Codex subscription auth and
  Codex SDK integration are out of scope.

See the upstream OpenCode Go docs at `https://opencode.ai/docs/console/go` and
the OpenCode Terms of Use at `https://opencode.ai/legal/terms-of-service`
(upstream links verified 2026-12-21).
Operator enablement, secure key handling and gated live verification are in
`docs/opencode-go-runbook.md`.

## Explanation response shape

Successful explanation:

```json
{
  "text": "Plain-text explanation grounded only in the supplied evidence and uncertainty.",
  "status": "ok",
  "provider": "openai",
  "model": "configured-model-name"
}
```

Structured failure/unknown state:

```json
{
  "text": "Explanation unavailable: <fixed sanitized reason> Deterministic evidence and advisory decision are unchanged.",
  "status": "failed",
  "provider": "openai",
  "model": "configured-model-name",
  "failure": {
    "code": "credential_rejected",
    "detail": "The explanation provider rejected the configured credentials (HTTP 401)."
  }
}
```

- `status` is `ok`, `failed` (configured attempt failed) or `unknown`
  (not configured or no remaining shared budget).
- `failure` is required for `failed`/`unknown` and forbidden for `ok`. Its
  `detail` is always a fixed sanitized string: raw upstream bodies, exception
  text, provider URLs and credentials are never copied into the response.
- `provider`/`model` are optional and only populated from validated runtime
  configuration (never from untrusted output).
- Existing explanations without `status`/`failure` remain valid; the schema
  extension is optional and backward compatible.

Failure codes: `not_configured`, `invalid_configuration`,
`credential_rejected`, `rate_limited`, `provider_error`, `unavailable`,
`timed_out`, `deadline_exceeded`, `empty_output`, `malformed_output`,
`policy_violation`, `decision_mismatch`, `action_claim`,
`tool_call_rejected`, `ungrounded_output`, `unexpected_error`.

Bounded structured runtime diagnostics for explanation and summary calls
(single-line JSON events with correlation ID, outcome, failure category and
numeric HTTP status when available) are documented in
[`docs/provider-diagnostics.md`](provider-diagnostics.md); effective provider
selection/precedence, failure mapping and safe offline diagnosis are in
[`docs/provider-diagnosis.md`](provider-diagnosis.md).

## Shared deadline and fallback flow

1. Required baseline evidence is gathered deterministically from Gateway and,
   when configured, AWX before any model-directed work. When an investigation
   model is configured, the bounded LangGraph loop may request allowlisted
   supplemental read-only AWX inspections within its limits. The deterministic
   `decision` and `failure_stage` are computed from the baseline rules and the
   response is validated.
2. If an explanation generator is configured, it receives a deep copy of that
   deterministic response plus the same `RequestBudget` created when the
   request was accepted. It never receives a fresh deadline. When no provider
   or model configuration or generator is supplied, no model call is made and
   the explanation is a structured `unknown`/`not_configured` fallback.
3. If `budget.remaining_seconds() <= 0`, the model is not called and the
   explanation is `{"status": "unknown", "failure": {"code": "deadline_exceeded", ...}}`.
4. Otherwise `ChatOpenAI` (LangChain) is built with the configured
   `base_url`, `api_key` and `model`, no bound tools, `max_retries=0` and a
   timeout equal to the remaining shared budget. For `opencode_go` the chain
   additionally carries the conversation's `x-opencode-session` and fixed
   application `User-Agent` headers (and the canonical Go base URL when none is
   configured). The bounded LangGraph summary path builds `ChatOpenAI` the
   same way through the shared transport, with one stable conversation session
   across its model turns and retries; OpenAI and OpenRouter headers are
   unchanged. The call is additionally bounded with
   `asyncio.wait_for(..., timeout=remaining)` and cancelled on timeout. Slow
   Gateway/AWX plus a slow model cannot extend the total request time.
5. Any exception, timeout, provider HTTP error, empty/malformed output or
   policy violation becomes a structured failure explanation. The deterministic
   response fields are never modified; the explanation is validated against the
   contract and a safe fallback is used if needed.
6. The deterministic category and recommended action are already final before
   step 2, so AWX-facing decisions never depend on waiting for model output.

## Explanation-only guard

The model is prompted to explain only the supplied JSON and to return plain
text, not JSON, with no invented facts, evidence identifiers, source links,
statuses or action claims. Untrusted output is additionally checked:

- `tool_call_rejected` — output contains LangChain tool calls/function calls.
- `empty_output` / `malformed_output` — whitespace-only, non-string content,
  oversized output, control characters or JSON-shaped structured output. Valid
  JSON objects/arrays are routed through structured-output validation wherever
  they appear (top-level, fenced, prefixed or embedded), and malformed
  JSON-shaped segments (unbalanced/mismatched brackets, quoted keys or other
  strong JSON syntax, JSON arrays, JSON-announcing labels such as `JSON:` /
  `Here is the JSON:`, or non-placeholder segments under generic labels/list
  markers) degrade to `malformed_output`. Balanced non-JSON prose placeholders
  (`{status}`, `{braces}`, `[see logs]`), solitary unmatched brace/bracket
  mentions in ordinary prose without JSON syntax (`A single brace { is
  harmless?`), single-number citations (`[1]`) and quoted literal braces
  (`"{}"`, `"{"`/`"}"`, including a single quoted `"{"`) remain accepted as
  plain text; unmatched openers with JSON lexical shape or under JSON/list
  context are still rejected.
- `decision_mismatch` — output emits a different decision category,
  recommended action or failure stage, or tries to supply structured decision
  fields.
- `action_claim` — output claims or implies an assistant, first-person,
  imperative, future/modal or targetless action was taken or authorized
  (including passive modal claims such as "The job will be restarted by the
  assistant.", "The job should/may have been restarted by the assistant." and
  "The job is going/about to be restarted by the assistant.", "Not only did
  ..." subject-auxiliary inversion claims such as "Not only did the assistant
  restart the job." / "Not only did I restart the job.", "Restarting the job
  now.", targetless future/modal/progressive/intent claims such as "The
  assistant will restart.", "The assistant needs to restart.", "The assistant
  is restarting.", "The model should execute." and "The response is deleting.",
  and `authorizes_action: true` or `advisory_only: false`). Grounded
  historical third-person descriptions of investigation/model/response/agent
  activity such as "The investigation started at 10:00.", "The investigation
  stopped after 12 seconds.", "The model updated its confidence." and "The
  agent created a report." are allowed, as are grounded passive/history
  descriptions of AWX jobs or external and owner-possessed runner/agent
  attributions such as "The AWX job was executed by the runner and failed.",
  "The assistant's runner executed the job." and "The assistant's job runner
  restarted the job.", negated statements such as "No action has been taken",
  and gerund-subject advisory/prohibition descriptions such as "Restarting the
  job is not allowed.", "Restarting the job requires authorization." and
  "Retrying the execution is not part of the decision.".
- `ungrounded_output` — output invents `ev-...` evidence identifiers or URLs
  not present in the supplied source-linked evidence/bindings.

The generator returns only the explanation text; deterministic fields,
evidence, source states, uncertainties and bindings are never taken from model
output. `advisory_only` remains `true`, `authorizes_action` remains `false`
and the service has no AFK, AWX or Kubernetes mutation, remediation or recovery
path and grants the explanation model no tools (the separate bounded graph
model may request only allowlisted read-only supplemental AWX job templates).

## Tests

`tests/test_explanations.py` runs against local OpenAI-compatible HTTP stubs on
`127.0.0.1` and injected fake LangChain chain hooks, with no live credentials:

- provider env/config wiring and secret redaction for OpenAI, OpenCode Go and OpenRouter;
- OpenCode Go outgoing request headers on both explanation and LangGraph summary
  paths (`x-opencode-session`, fixed `langchain-afk-investigator/<version>`
  User-Agent, API-key Bearer auth), canonical Go base URL default and Chat
  Completions path, fresh per-conversation session IDs with retry/turn reuse and
  uniqueness across summary, explanation and investigation conversations, and
  redaction of session values, API keys, base URLs and raw provider errors on
  failures and timeouts;
- LangGraph summary session stability across turns, distinct summary/explanation
  sessions for one investigation, distinct sessions across investigations,
  provider isolation, echoed-session/key guardrail rejection and deterministic
  field invariance (`tests/test_graph.py`), including no session minted for
  OpenAI, OpenRouter or summary paths without a valid OpenCode Go configuration;
- OpenAI and OpenRouter requests receive no OpenCode Go headers;
- shared transport request-builder contract and debug-only invalid-session
  fallback signalling (`tests/test_transport.py`);
- shared provider resolver single-owner canonical base URL defaulting;
- API, package and build metadata single-source version consistency;
- success through real `langchain_openai.ChatOpenAI` for all three provider
  configs with model/provider info, no tools in the request, no secret/URL in
  responses or logs, and deterministic fields identical to a baseline without
  explanations;
- shared fallback behavior for all three providers on HTTP 401, HTTP 429,
  HTTP 500, empty output and malformed provider payloads;
- missing/invalid/`none` configuration, credential rejection, provider
  failures, timeouts, empty/malformed output, tool calls, category/action/stage
  disagreement, action claims and ungrounded output all preserve deterministic
  fields and return contract-valid structured explanations;
- shared deadline behavior for slow models, slow Gateway/AWX plus model,
  exhausted budgets (model skipped), sync slow model abandonment and
  remaining-budget forwarding (no fresh timer);
- read-only/no-tools boundary and schema acceptance/rejection for structured
  explanation failures;
- an optional live-provider check skipped unless `AFK_EXPLANATION_LIVE_TEST=1`
  and a valid runtime provider configuration are present.

# OpenCode Go Enablement and Verification Runbook

Operator runbook for explicitly opting into OpenCode Go for the optional
LangChain explanation path and the bounded LangGraph summary path, and for
verifying a Go-configured deployment safely. OpenCode Go is never enabled by
default; no extra configuration mechanism or runtime policy gate is added, and
deploying it still requires the deployment owner's policy decision.

## Scope and policy prerequisites

Before enabling OpenCode Go, the deployment owner must confirm the deployment's
traffic qualifies and record that policy decision:

- OpenCode Go is for the subscriber's internal use only; resale and
  sublicensing are not permitted. Confirm the deployment's traffic qualifies
  before routing investigations through it.
- OpenCode applies abuse monitoring to OpenCode Go traffic and may enforce
  limits or suspend accounts for non-compliant or abusive client behavior.
  Requests therefore carry the required per-conversation `x-opencode-session`
  header and fixed application `User-Agent` described below.
- Sharing OpenCode Go accounts, API keys or credentials with third parties
  without OpenCode's written approval is prohibited. Keep credentials in the
  deployment's runtime secret configuration and never share them.
- Only the documented API-key plus required-header client contract is
  implemented. OAuth/browser login, ChatGPT/Codex subscription auth and Codex
  SDK integration are out of scope.
- Enabling OpenCode Go does not change deterministic decisions, failure-stage
  rules, request budgets, read-only rules, inspection allowlists or limits, and
  the service never triggers remediation, development, recovery or deployment
  jobs.

See the upstream [OpenCode Go documentation](https://opencode.ai/docs/console/go)
and [OpenCode Terms of Use](https://opencode.ai/legal/terms-of-service).
Upstream links verified 2026-12-21: the Go API is hosted at
`https://opencode.ai/inference/go` with OpenAI-compatible paths under
`/openai/v1`, clients must identify with their own application `User-Agent` and
send a stable `x-opencode-session` per conversation, and use is limited to the
subscriber's internal use with no resale, sublicensing or credential sharing
and subject to abuse monitoring. Related implementation details are in
[`docs/explanations.md`](explanations.md) and
[`docs/graph-investigation.md`](graph-investigation.md).

## Exact opt-in provider variables

Both model paths are opt-in, explicit and independent. Explanation variables do
not enable the bounded LangGraph summary model, and investigation variables do
not enable explanation generation. Configure only the path(s) you intend to
enable, or configure both for full verification.

| Variable | Path | Required | Meaning |
| --- | --- | --- | --- |
| `AFK_EXPLANATION_PROVIDER` | Explanations | Yes to enable explanations via OpenCode Go | Set to `opencode_go` (the `opencode` alias normalizes to `opencode_go`). `none`, `disabled`, `off`, empty or unset leaves explanations unconfigured. |
| `AFK_EXPLANATION_MODEL` | Explanations | Yes when the explanation provider is selected | Model identifier supplied at runtime. |
| `AFK_INVESTIGATION_PROVIDER` | Bounded LangGraph summary | Yes to enable summary generation via OpenCode Go | Set to `opencode_go` (the `opencode` alias normalizes to `opencode_go`). `none`, `disabled`, `off`, empty or unset leaves the summary model unconfigured. |
| `AFK_INVESTIGATION_MODEL` | Bounded LangGraph summary | Yes when the investigation provider is selected | Model identifier supplied at runtime. |
| `OPENCODE_GO_API_KEY` | Both | Yes for each enabled path | Runtime OpenCode Go API key. Both paths read this same variable; it is never committed, returned or logged. |
| `OPENCODE_GO_BASE_URL` | Both | No | Optional base URL override. When absent, both paths default to the canonical Go base URL below. Use an override only for local stubs or equivalent OpenAI-compatible proxies. The value must be `http`/`https` with no userinfo, query or fragment. |

Missing or invalid model, base URL or API-key configuration for a selected
provider produces a bounded, schema-valid structured failure
(`invalid_configuration`) on that path without failing the deterministic
investigation. An explicit `none`, or no provider configuration, produces a
structured `not_configured` state.

Deployment-wide Gateway, AWX, deadline and API admission settings are unchanged;
see [`README.md`](../README.md) and [`docs/gateway-integration.md`](gateway-integration.md).
Do not change deterministic decisions, budgets, read-only rules, inspection
limits or policy settings as part of OpenCode Go enablement.

### Example runtime configuration

Inject `OPENCODE_GO_API_KEY` from the secret store at process start, without
echoing it, writing it to a file, enabling shell tracing or putting a literal
key in a command line or history:

```bash
# Runtime-only opt-in; model IDs come from configuration management.
export AFK_EXPLANATION_PROVIDER=opencode_go
export AFK_EXPLANATION_MODEL="<explanation-model-id>"
export AFK_INVESTIGATION_PROVIDER=opencode_go
export AFK_INVESTIGATION_MODEL="<summary-model-id>"
# OPENCODE_GO_BASE_URL intentionally unset: defaults to the canonical Go base URL.
# OPENCODE_GO_API_KEY is injected from the secret store (never echoed here).
```

To enable only one path, configure only that path's `AFK_*_PROVIDER` and
`AFK_*_MODEL` variables together with `OPENCODE_GO_API_KEY`.

## Canonical endpoint and request behavior

The canonical OpenCode Go base URL is:

`https://opencode.ai/inference/go/openai/v1`

Chat Completions requests resolve to the canonical endpoint:

`https://opencode.ai/inference/go/openai/v1/chat/completions`

Both the explanation path and the bounded LangGraph summary path reuse the
shared provider-aware transport helpers in `src/afk_investigator/transport.py`
and send every Chat Completions request with:

- `Authorization: Bearer <OPENCODE_GO_API_KEY>` using the configured runtime
  API key;
- `x-opencode-session` set to a fresh, opaque, random per-conversation session
  identifier (32-character lowercase hexadecimal UUID4). One explanation
  conversation is one explanation request and its retries. One summary
  conversation is one bounded LangGraph investigation across all model turns
  and retries. Summary and explanation conversations for the same
  investigation receive distinct values, separate investigations or requests
  never share a value, it is never a global constant, it contains no
  credentials or personal data, and it is never returned or logged;
- the fixed application `User-Agent`
  `langchain-afk-investigator/<installed-version>` derived from the installed
  package version, rather than a generic OpenAI SDK or HTTP-library User-Agent;
- the runtime-configured model identifier and no tools on the explanation path.
  The bounded graph model may request only allowlisted read-only supplemental
  AWX inspection templates within existing limits.

`OPENCODE_GO_BASE_URL` keeps its override semantics for local stubs and
equivalent OpenAI-compatible proxies; missing base URL configuration defaults to
the canonical Go URL through the shared provider resolver. OpenAI and OpenRouter
explanation and summary requests are unchanged, receive no OpenCode Go headers
and do not mint conversation session identifiers; summary paths without a valid
OpenCode Go configuration also mint no session. All requests remain bounded by
the shared request
deadline. Provider failures and timeouts map to fixed sanitized failure
codes/details; API keys, base URLs, raw provider errors and session values are
redacted from responses and logs, and third-party HTTP client logging is
suppressed during model calls.

## Secure API-key storage and handling

- Store the key only in the deployment's secret store or vault and inject it as
  runtime environment configuration at process start. Never commit it, bake it
  into container images or build arguments, place it in documentation,
  fixtures, tickets or chat, or write it to logs.
- `OPENCODE_GO_API_KEY` is never included in response bodies, contract errors,
  source links, uncertainty details or exception text, and
  `ExplanationConfig` excludes it from `repr`. `AFK_API_AUTH_TOKEN` is a
  separate service authentication secret and is also never logged or echoed.
- Do not share the key or account credentials with third parties without
  OpenCode's written approval. Apply least privilege, rotate or revoke the key
  with OpenCode if exposure is suspected, and re-deploy through the secret
  store.
- Avoid shell history or tracing when exporting credentials: disable `set -x`
  and history capture for the session, prefer orchestrator-managed environment
  injection, and never place literal keys in command lines.
- The gated live verification checks read credentials only from runtime
  environment variables, never print or persist the key, and report only fixed
  messages, HTTP status codes and fixed contract failure codes.

## Verification

### Offline automated checks (default)

```bash
python3 -m pytest -q -rs tests/test_opencode_go_live.py
python3 -m pytest -q tests/test_explanations.py tests/test_graph.py
python3 -m pytest -q
```

The offline suite covers both model paths' shared request builder and required
headers, conversation session semantics (including no session identifier minted
for OpenAI, OpenRouter or summary paths without a valid OpenCode Go
configuration), the shared provider
resolver's canonical Go base URL default and override handling, secret/error
redaction, deterministic decision invariance and the gated checks' request
builder and skip-path helpers. All live checks are skipped by default and no
live credentials are required for normal CI.

With `AFK_OPENCODE_GO_LIVE_TEST` unset, the two live tests in
`tests/test_opencode_go_live.py` are reported as skipped with static skip
reasons; skip reasons, logs and output contain no credential values and no
files or session state are persisted. Even setting placeholder provider
variables without the explicit flag does not enable them.

### Gated live OpenCode Go Chat Completions request

Prerequisites: `AFK_OPENCODE_GO_LIVE_TEST=1`, runtime OpenCode Go configuration
from either path (`AFK_EXPLANATION_PROVIDER=opencode_go`,
`AFK_EXPLANATION_MODEL` and `OPENCODE_GO_API_KEY`, or the
`AFK_INVESTIGATION_*` equivalents), and `OPENCODE_GO_BASE_URL` unset for the
canonical target. Inject credentials from the secret store; do not paste them
into the command line.

```bash
AFK_OPENCODE_GO_LIVE_TEST=1 python3 -m pytest -q tests/test_opencode_go_live.py -k chat_completions
```

The check builds a normal Chat Completions POST using the shared transport
helpers, sends the API-key Bearer header, a fresh `x-opencode-session` and the
fixed application `User-Agent`, and expects HTTP 200. It never prints or
persists the key or raw provider error body; failures report only fixed text or
the HTTP status code. Remove the flag to restore default skipping.

### Gated live `POST /v1/investigations`

Prerequisites: `AFK_OPENCODE_GO_LIVE_TEST=1`; both OpenCode Go paths configured
(`AFK_EXPLANATION_PROVIDER=opencode_go`, `AFK_EXPLANATION_MODEL`,
`AFK_INVESTIGATION_PROVIDER=opencode_go`, `AFK_INVESTIGATION_MODEL`,
`OPENCODE_GO_API_KEY`, optional `OPENCODE_GO_BASE_URL`); live Gateway runtime
configuration (`AFK_GATEWAY_BASE_URL`, `AFK_GATEWAY_TOKEN`); optional AWX
configuration and inspection variables if used; `AFK_LIVE_AFK_RUN_ID` set to a
known existing run (test-harness variable, not a service setting); and
`AFK_API_AUTH_TOKEN` when service authentication is enabled (the test sends it
as a Bearer header without logging it).

```bash
AFK_OPENCODE_GO_LIVE_TEST=1 AFK_LIVE_AFK_RUN_ID="<run-id>" \
  python3 -m pytest -q tests/test_opencode_go_live.py -k investigation
```

The check builds the app from runtime configuration, sends `POST
/v1/investigations` with the requested `afk_run_id`, expects HTTP 200, and
validates the contract-1.1 response. It asserts schema-valid summary and
explanation states are present and usable (`status: "ok"`; `provider:
"opencode_go"` on the explanation state), deterministic advisory fields
(`advisory_only: true`, `authorizes_action: false`), no remediation or
development report fields, and no credential or base-URL leakage in the
response text. Because the check drives the running app over HTTP, it
validates response states rather than capturing wire-level request headers;
required-header compliance on both model paths is covered by the offline
transport and builder checks above. It never triggers remediation or
development jobs; the service has no mutation path, and response fields must
not report remediation/development actions. Automated AWX job-events
confirmation is subject to the external blockers below.

## Verification notes and current blockers

Observed in this worktree on 2026-12-21 (UTC):

- **Offline automated checks — passed:** targeted checks for
  `tests/test_explanations.py`, `tests/test_graph.py` and
  `tests/test_opencode_go_live.py`, and the full `python3 -m pytest -q` suite,
  passed. The two gated live checks were skipped by default without
  `AFK_OPENCODE_GO_LIVE_TEST=1`; the skip path printed and persisted no
  credentials.
- **Gated live OpenCode Go Chat Completions request — not executed:** no real
  OpenCode Go credentials were available in this environment. This check
  remains operator-executed as documented above and is skipped by default.
- **Gated live `POST /v1/investigations` — not executed:** no real OpenCode Go
  credentials, live Gateway/AWX runtime configuration or live AFK run ID were
  available. This check remains operator-executed and skipped by default. It
  validates response states and credential/base-URL non-leakage rather than
  capturing wire-level request headers, and its no-mutation assertion is
  limited to the validated read-only contract fields because supplemental AWX
  job-events inspection is externally blocked.
- **Full evidence-cited verification — BLOCKED:** external blocker states
  observed with `gh issue view` on 2026-12-21:
  - **#34 OPEN** — "Fix Gateway run lookup path and response contract mismatch
    with deployed OpenCode Gateway": baseline Gateway evidence-cited
    verification is blocked on #34.
  - **#35 OPEN** — "Fix AWX baseline job lookup query returning HTTP 400 for
    afk_run_id filter": full AWX baseline evidence-cited verification is
    blocked on #35.
  - **#37 OPEN** — "Fix supplemental AWX job-events URL returning HTTP 404 on
    configured AWX": supplemental AWX inspection verification (and automated
    AWX job-events confirmation) is blocked on #37. Issue #50 fixes the
    job-events URL endpoint in code (`/api/v2/jobs/<job_id>/job_events/`);
    live retest remains pending deployment.

  Full evidence-cited verification remains blocked on #34 and #35, and
  supplemental AWX inspection verification remains blocked on #37, until those
  issues are resolved. Re-check the issue states and re-run the operator live
  verification when they are closed; do not claim full evidence-cited
  verification while they remain unresolved.

- **Issue #50 investigation and retest status (observed 2026-12-29):** code
  inspection and offline fixtures prove two defects: merged Gateway-sourced
  bindings poisoned OpenCode activity/runner session-binding proof, and the
  supplemental job-events URL used `/events/` instead of AWX's `/job_events/`
  subresource (open blocker #37). Both are fixed with offline regression
  coverage, and terminal job failures now preserve the
  `AWX inspection job did not complete successfully.` warning across event
  errors while launch/status lookup failures no longer use job-event wording.
  **Missing-data finding:** no fixture or repository file contains run
  `01MAZ2M77H3C8TSHR534PA0TMW` or AWX job `18153`; only run
  `01MA67RHF2B43E3TCM9EM43WRJ` (jobs `18040`/`18042`) is recorded. Live
  bindings, session IDs and job 18153 status/event HTTP outcomes remain
  unobserved. **Retest not executed here:** no deployed service, live
  Gateway/AWX configuration or live credentials were available. After
  deployment, retest that run and record only contract statuses/warnings, HTTP
  status codes and issue states (no secrets); do not claim full evidence-cited
  verification while #34, #35 or #37 remain open. See
  `docs/awx-integration.md` for the full finding and checklist.
- **Secret hygiene — observed:** no credentials, session identifiers or raw
  provider error bodies were recorded here; only the documented canonical
  public Go base URL and fixed sanitized failure codes appear. Record future
  live outcomes as status codes, fixed contract codes and issue states only.

# Provider Diagnosis: Effective LLM Selection and Rate-Limit Response

Diagnosis for issue #45: how the deployed AFK Investigator selects its LLM
provider and model for the two independent model paths, what missing/invalid
configuration and runtime failures mean, why a provider failure is not
evidence of quota or entitlement trouble, and how an operator can verify the
effective configuration safely and read-only. This document changes no runtime
behaviour and adds no provider switch, retry, remediation or mutation path.

For runtime structured diagnostic events emitted during requests, see
[`docs/provider-diagnostics.md`](provider-diagnostics.md).

## Evidence status: offline environment

**Deployment evidence unavailable in this offline environment.** This diagnosis
was prepared in a repository worktree with no live deployment, Kubernetes,
Gateway, AWX or provider access, and no live credentials. The following were
not observed and must not be treated as observed facts:

- **Image identity**: deployed image reference/tag/digest and the deployed
  image's OCI revision label were not observed.
- **Deployed pod configuration**: actual Deployment/Pod env values, `envFrom`
  references, mounted secrets, replica count and runtime wiring were not
  observed.
- **Live provider/model selection**: whether the deployed process sets
  `AFK_INVESTIGATION_PROVIDER`/`AFK_INVESTIGATION_MODEL` or
  `AFK_EXPLANATION_PROVIDER`/`AFK_EXPLANATION_MODEL`, and which provider/model
  those resolve to, was not observed.
- **Live HTTP status**: no provider request was made, so no live HTTP status,
  response headers or provider response body were observed.

No live provider, Gateway, AWX or Kubernetes network calls were made, and no
credentials were read or required. Everything below separates recorded
repository evidence, offline-observed behaviour, and unconfirmed hypotheses.

### Recorded repository evidence (not live deployment observation)

- **Source and offline tests (recorded contract):** provider resolution and
  precedence are implemented in `src/afk_investigator/explanations.py`,
  `src/afk_investigator/graph.py`, `src/afk_investigator/transport.py` and
  `src/afk_investigator/service.py`, and exercised offline by
  `tests/test_provider_diagnosis.py`, `tests/test_explanations.py`,
  `tests/test_graph.py`, `tests/test_transport.py` and
  `tests/test_opencode_go_live.py`. Those offline tests were run in this
  worktree and pass without live credentials; they are recorded behavioural
  evidence, not deployment observations.
- **OpenCode Go runbook snapshot:** `docs/opencode-go-runbook.md`
  ("Verification notes and current blockers") records observations made in a
  worktree on 2026-12-21 (UTC): offline automated checks passed; both gated
  live checks were **not executed** because live OpenCode Go credentials,
  live Gateway/AWX configuration and a live run ID were unavailable; full
  evidence-cited verification was recorded as blocked on #34 and #35 and
  supplemental AWX job-events verification as blocked on #37, observed with
  `gh issue view` on 2026-12-21. Those are historical recorded notes, not a
  current live claim; no issue tracker or deployment was queried in this
  offline environment. Repository git history in this snapshot contains the
  merged PR #41 OpenCode Go transport/summary/runbook work and the merged
  PR #43 Gateway/AWX lookup fixes referencing #34/#35, but live re-verification
  remains operator-executed.
- **Container build contract:** `docs/container-builds.md` records that
  published images are immutable commit-tagged artifacts with an
  `org.opencontainers.image.revision` label and that workflows verify image
  digest/labels before moving tags. It does not record which image is currently
  deployed; image identity remains unavailable here.
- **Recorded live-run fixtures:** `docs/gateway-integration.md` and
  `docs/awx-integration.md` describe fixtures modeled on verified live run
  `01MA67RHF2B43E3TCM9EM43WRJ`, including
  `tests/fixtures/gateway/run_live_01MA67RHF2B43E3TCM9EM43WRJ.json`,
  `tests/fixtures/gateway/bindings_live_01MA67RHF2B43E3TCM9EM43WRJ.json` and
  `tests/fixtures/awx/jobs_live_01MA67RHF2B43E3TCM9EM43WRJ.json`. The Gateway
  run fixture contains a `data.run.provider` value of `"opencode"`. That field
  is the **AFK run's metadata** from the Gateway API, not the investigator's
  LLM provider selection; it cannot be used to infer
  `AFK_INVESTIGATION_PROVIDER` or `AFK_EXPLANATION_PROVIDER`. These fixtures
  record no investigator image, pod configuration, LLM provider/model or
  provider HTTP status.
- **Contract schema fixtures:** `fixtures/valid/response_with_explanation.json`
  and `fixtures/valid/response_with_explanation_failure.json` illustrate the
  response shape with a generic example provider and fixed sanitized failure
  detail. They are not deployment observations.
- **Related issue context:** the issue context references #36, #40, #42,
  PR #41 and PR #43. `docs/opencode-go-runbook.md` is the recorded #40
  runbook; PR #41 and PR #43 are represented in repository history as above.
  No concrete recorded artifact for #36 or #42 exists in this repository
  snapshot, so no facts are inferred from them.

### Recorded evidence vs hypotheses

Observed facts are limited to configuration resolution and provider-call
outcomes (fixed sanitized response categories and, for the explanation path
only, the fixed response detail text stating a mapped HTTP status; runtime
provider diagnostic events logged for both paths may include the numeric HTTP
status — see `docs/provider-diagnostics.md`). The following are
**hypotheses only** and are not confirmed by any response code or offline
evidence here:

- `rate_limited` (mapped from HTTP 429) does **not** distinguish provider
  quota exhaustion, plan/credit limits, per-account or per-model rate limits,
  abuse-enforcement throttling, or transient upstream capacity. Confirming
  quota/entitlement/throttling requires authorized provider-account or
  provider-support evidence, which is unavailable here.
- `credential_rejected` (mapped from HTTP 401 or 403) does **not** distinguish
  an invalid/revoked key, insufficient key scope, account entitlement or
  policy block, or provider-side authentication failure.
- `provider_error` (other HTTP 4xx, or any HTTP status at or above 500,
  including 501 and 503) does **not** distinguish unsupported model/endpoint,
  upstream outage, proxy/ingress mismatch or transient capacity.
- `unavailable` (connection/network-style exception) does **not** distinguish
  DNS, TLS, proxy/firewall, refused connection or provider outage, and is not
  evidence of quota.
- `timed_out` or `deadline_exceeded` does **not** prove provider throttling:
  the shared request budget may have been consumed by earlier Gateway/AWX,
  summary or explanation steps, or the provider may simply have been slow.

Record hypotheses explicitly as unconfirmed; do not promote them to observed
facts.

## Provider selection and precedence

Both model paths are explicitly opt-in and independent. The selector variable
determines the provider; the selected provider determines **which**
provider-specific base URL/API key pair is read. There is **no default
provider**, **no automatic provider switch or fallback**, no cross-provider
credential lookup and no retry (`max_retries=0`). Setting another provider's
base URL or API key does nothing unless that provider is selected.

Selector normalization strips whitespace, lowercases, maps hyphens/spaces to
underscores and maps the `opencode` alias to `opencode_go`. Empty string,
`none`, `disabled` and `off` normalize to `none`; an unrecognized selector
normalizes to `invalid`.

| Selected provider | Required pair | Base URL requirement | Key requirement |
| --- | --- | --- | --- |
| `openai` | `OPENAI_BASE_URL`, `OPENAI_API_KEY` | Required; valid http/https URL with no userinfo, query or fragment | Required valid token |
| `opencode_go` | `OPENCODE_GO_BASE_URL`, `OPENCODE_GO_API_KEY` | Optional; canonical OpenCode Go base URL (documented in `docs/explanations.md` and `docs/opencode-go-runbook.md`) is applied only when `OPENCODE_GO_BASE_URL` is absent; an explicit value, including empty or invalid, keeps override semantics and is validated | Required valid token |
| `openrouter` | `OPENROUTER_BASE_URL`, `OPENROUTER_API_KEY` | Required; valid http/https URL with no userinfo, query or fragment | Required valid token |

Shared resolution order in `resolve_provider_config` (used by both paths):

1. Provider is `None` (selector absent) -> `not_configured`.
2. Normalized provider is `none` (`none`, `disabled`, `off`, empty) ->
   `not_configured`.
3. Provider is not one of `openai`, `opencode_go`, `openrouter` ->
   `invalid_configuration`.
4. Model is missing or invalid (`valid_token` rejects empty, whitespace and
   control/non-visible-ASCII values) -> `invalid_configuration`.
5. Effective base URL is missing or invalid (`normalize_base_url` rejects
   empty, whitespace, non-http/https, missing host, userinfo, query and
   fragment) -> `invalid_configuration`.
6. Selected provider's API key is missing or invalid (`valid_token`) ->
   `invalid_configuration`.
7. Otherwise the config resolves; only then is a provider request built.

### Summary path (bounded LangGraph)

- Selector variables: `AFK_INVESTIGATION_PROVIDER`,
  `AFK_INVESTIGATION_MODEL`.
- `investigation_env_present` is true when **either** variable is present.
  When neither is present, `investigation_model_from_env` returns `None`, no
  summary model is constructed, required baseline Gateway/AWX evidence is
  still gathered deterministically, and the response summary is `unavailable`
  with failure code `not_configured`.
- When either variable is present, `investigation_config_from_env` reads the
  normalized provider, the model identifier and — only when the provider is
  supported — that provider's `*_BASE_URL`/`*_API_KEY` pair into the shared
  `ExplanationConfig` type. `InvestigationService` builds
  `LangChainInvestigationModel` unless a model is injected.
- `LangChainInvestigationModel` resolves and validates the config with the
  shared resolver. A config failure raises `InvestigationModelError(code)`
  before any transport or network activity; the summary becomes `unavailable`
  with that fixed code and the deterministic investigation is unchanged.
- Only a valid `opencode_go` config uses OpenCode Go transport/session
  headers. Configuration validity, budget bounding, read-only tools and
  deterministic decisions are unchanged by provider selection.

### Explanation path

- Selector variables: `AFK_EXPLANATION_PROVIDER`,
  `AFK_EXPLANATION_MODEL`. `EXPLANATION_ENV_VARS` is the eight-variable tuple
  of those two plus all six provider pair variables (`OPENAI_*`,
  `OPENCODE_GO_*`, `OPENROUTER_*`).
- `explanation_env_present` is true when **any** of the eight variables is
  present. When none is present and no generator/config is injected, no
  generator is built and the response explanation is `unknown` with failure
  code `not_configured`; no model call is made.
- `ExplanationConfig.from_env` reads `AFK_EXPLANATION_PROVIDER` (absent ->
  `None`, otherwise `normalize_provider`), reads `AFK_EXPLANATION_MODEL`, and
  reads a provider pair only when the provider is one of the supported three.
  It performs no cross-provider lookup and has no default provider.
- Precedence nuance: because provider pair variables are shared and belong to
  `EXPLANATION_ENV_VARS`, configuring only the summary path with a shared
  provider pair (for example `OPENAI_*` for an `openai` summary model) makes
  `explanation_env_present` true and can construct an inert explanation
  generator. With `AFK_EXPLANATION_PROVIDER` unset that generator resolves to
  `not_configured` and makes no explanation call. Conversely, explanation
  variables do not set `investigation_env_present` (only the two
  `AFK_INVESTIGATION_*` variables do), so no summary model is constructed from
  explanation-only configuration.
- `ExplanationGenerator` resolves with the shared resolver; config failures
  become structured `failed`/`invalid_configuration` or
  `unknown`/`not_configured` explanations without calling a model. Successful
  calls return `status: "ok"` plus canonical provider and valid model; failures
  return fixed sanitized codes/details. No tools are bound; the timeout and
  `asyncio.wait_for` bound are the remaining shared request budget.

### Effective response states

| Resolution outcome | Explanation state | Summary state | Model call made? |
| --- | --- | --- | --- |
| Path not env-present | `unknown` / `not_configured` | `unavailable` / `not_configured` | No |
| Explicit `none` (or `disabled`/`off`/empty) | `unknown` / `not_configured` | `unavailable` / `not_configured` | No |
| Provider selector absent (`provider is None`) | `unknown` / `not_configured` | `unavailable` / `not_configured` | No |
| Unrecognized provider or missing/invalid model, base URL or API key | `failed` / `invalid_configuration` | `unavailable` / `invalid_configuration` | No |
| Config resolved | Provider call attempted | Provider call attempted | Yes, within remaining shared budget |

The explanation response may include canonical `provider` and valid `model`
from resolved config; invalid provider/model values are never echoed.

### OpenCode Go session header vs provider selection

`x-opencode-session` is a transport header generated only when the selected
provider resolves as a valid `opencode_go` configuration. It is a fresh opaque
per-conversation identifier (one explanation conversation, or one bounded
LangGraph investigation across its turns/retries), never a provider selector,
config variable, credential or proof of account entitlement/throttling. It is
never logged or returned; an invalid/missing session value is replaced with a
fresh identifier and only a fixed DEBUG message is logged. OpenAI and
OpenRouter requests never receive this header, and invalid `opencode_go`
configurations mint no session and do not use OpenCode Go transport. Presence
or absence of this header distinguishes OpenCode Go transport, not which
provider is configured in deployment, and the Gateway run fixture's `provider:
"opencode"` field is unrelated run metadata.

## Failure mapping and rate-limit response

Both paths share the provider-exception mapper. It reads a numeric
`status_code` or `response.status_code` without copying raw bodies or
exception text, and returns fixed sanitized categories/details:

| Condition | Failure code | Explanation fixed detail includes | Summary fixed detail |
| --- | --- | --- | --- |
| HTTP 401 | `credential_rejected` | `(HTTP 401)` | Credentials rejected; no status text |
| HTTP 403 | `credential_rejected` | `(HTTP 403)` | Credentials rejected; no status text |
| HTTP 429 | `rate_limited` | `(HTTP 429)` | Rate limit exceeded; no status text |
| Other HTTP 4xx | `provider_error` | `(HTTP <status>)` | Provider returned an error; no status text |
| HTTP >= 500 (including 501 and 503) | `provider_error` | `The explanation provider returned HTTP <status>.` | Provider returned an error; no status text |
| Timeout exception/name | `timed_out` | Fixed timeout detail | Fixed timeout detail |
| Connection/connect/network/unavailable exception name | `unavailable` | Fixed unreachable detail | Fixed unreachable detail |
| JSON/parse/validation exception name | `malformed_output` | Fixed malformed detail | Fixed malformed detail |
| API/response/provider exception name | `provider_error` | Fixed provider-error detail | Fixed provider-error detail |
| Anything else, or expired budget before an explanation call | `unexpected_error` or `deadline_exceeded` | Fixed detail | Fixed detail |

Response-content guardrails additionally produce `empty_output`,
`policy_violation`, `decision_mismatch`, `action_claim`, `tool_call_rejected`
and `ungrounded_output`; these are output checks, not provider HTTP statuses.

- **HTTP status observability:** the explanation path's fixed response detail
  includes the mapped HTTP status; the summary path exposes only the sanitized
  failure code and its fixed detail in the response (its fixed detail does not
  include status text). Bounded runtime provider diagnostic events emitted on
  the `afk_investigator.diagnostics` logger include the numeric `http_status`
  when available for both summary and explanation calls (see
  `docs/provider-diagnostics.md`). Existing warning logs record
  `Investigation summary generation failed (<code>)`,
  `Explanation generation failed (<code>)` or
  `Explanation generation failed unexpectedly` for the service unexpected-error
  fallback, plus the structured diagnostic event. Raw provider error bodies,
  exception text, base URLs, API keys and session identifiers are never returned
  or logged, and third-party HTTP client logging is suppressed during model
  calls.
- **Do not confuse API admission 429 with provider 429:** the investigator's
  own HTTP boundary returns HTTP 429 with fixed `invalid_request`/`rejection`
  (`request`/`rate_limited` or concurrency-limited) and `Retry-After` before
  any Gateway/AWX/model work. That is local admission control, not a provider
  rate limit. A provider rate limit appears inside an HTTP 200 investigation
  response as `summary.status: "unavailable"` and/or `explanation.status:
  "failed"` with failure code `rate_limited`.
- **No automatic switch or remediation:** provider failures do not switch
  providers, retry, reset the shared request deadline, alter deterministic
  `decision`/`failure_stage`/evidence fields or authorize action. Gateway/AWX
  evidence failures are source-state problems, not LLM provider selection
  problems; switching the LLM provider is not a fix for them.

## Safe read-only operator verification procedure

Use this only with authorized read-only deployment access and authorized
credentials injected from the deployment's secret store. All commands below
are read-only and must not print secret values, tokens, raw environment dumps,
raw provider error bodies, full base URLs or session identifiers. Do not
enable shell tracing or paste credentials into command lines or history.

### 1. Record image identity and deployment configuration presence

Record the deployed image reference/digest and, where available through
read-only image metadata, the `org.opencontainers.image.revision` label
described in `docs/container-builds.md`. Examples with placeholders:

```bash
kubectl -n <namespace> get deployment <deployment> \
  -o jsonpath='{.spec.template.spec.containers[*].image}{"\n"}'
kubectl -n <namespace> get pod -l <selector> \
  -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[*].image}{" "}{.status.containerStatuses[*].imageID}{"\n"}{end}'
```

List env variable names and `envFrom` references only; never values:

```bash
kubectl -n <namespace> get deployment <deployment> \
  -o jsonpath='{range .spec.template.spec.containers[0].env[*]}{.name}{"\n"}{end}'
kubectl -n <namespace> get deployment <deployment> \
  -o jsonpath='{range .spec.template.spec.containers[0].envFrom[*]}{.secretRef.name}{" "}{.configMapRef.name}{"\n"}{end}'
```

List referenced secret/configMap keys only (never `.data` values):

```bash
kubectl -n <namespace> get secret <secret-name> \
  -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
kubectl -n <namespace> get configmap <configmap-name> \
  -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
```

Do **not** use `kubectl describe`, `kubectl get -o yaml`/`-o json`, `.data`
value access, secret decoding, or `env`/`printenv` in a pod for this
diagnosis: those can dump secret values. Record only booleans for presence of
expected names: `AFK_INVESTIGATION_PROVIDER`, `AFK_INVESTIGATION_MODEL`,
`AFK_EXPLANATION_PROVIDER`, `AFK_EXPLANATION_MODEL`, and the selected
provider's base URL/API key pair variables (`OPENAI_*`, `OPENCODE_GO_*`,
`OPENROUTER_*`). Do not record values here; resolve them sanitized in step 2.

### 2. Run the offline diagnosis script for effective non-secret config

Run the read-only script with the same runtime environment (for example
through your standard authorized read-only debug path in the service
container, or an isolated offline shell with the same secret injection):

```bash
python3 scripts/diagnose_provider.py
```

The script makes **no network calls** and prints JSON only (`mode:
"offline-read-only"`, `network_calls: false`) with one object per path
(`explanation`, `summary`) containing: `env_present`, normalized
`selected_provider`, `provider_supported`, `model` (only when valid),
`model_configured`, `model_valid`, `base_url_configured`, `base_url_source`
(`configured`, `canonical_default` or `missing`), `base_url_valid`,
`api_key_configured`, `api_key_valid`, `resolution` (`resolved`,
`not_configured` or `invalid_configuration`) and `opencode_go_transport`.
It never prints API keys, tokens, base URL values, invalid raw model values,
raw environment dumps, provider errors, prompts or session identifiers, and
it performs no writes or provider switching.

Interpretation: `env_present: false` means that path makes no model call;
`not_configured` matches `unknown`/`not_configured` on explanations and
`unavailable`/`not_configured` on summaries; `invalid_configuration` matches
`failed`/`invalid_configuration` on explanations and
`unavailable`/`invalid_configuration` on summaries; `resolved` means the
configuration is valid and a provider call would use the reported provider and
model (the call itself may still fail at runtime with a category below).
`opencode_go_transport: true` means OpenCode Go request headers (including
`x-opencode-session`) would be applied; it is not a quota/entitlement signal.

### 3. Observe a provider response only with explicit enablement

By default all tests are offline and make no provider calls. Any live provider
call requires authorized credentials plus explicit enablement; follow the
gated pattern in `tests/test_opencode_go_live.py` and
`docs/opencode-go-runbook.md`:

```bash
AFK_OPENCODE_GO_LIVE_TEST=1 python3 -m pytest -q tests/test_opencode_go_live.py -k chat_completions
AFK_EXPLANATION_LIVE_TEST=1 python3 -m pytest -q tests/test_explanations.py -k test_optional_live_provider_explanation_check
```

The gated live check for `POST /v1/investigations` additionally requires both
OpenCode Go paths, live Gateway/AWX runtime configuration and
`AFK_LIVE_AFK_RUN_ID`, and is documented in `docs/opencode-go-runbook.md`.
These checks read credentials only from runtime environment variables, never
print or persist the bearer credential, keys or raw error bodies, and report
only fixed messages, HTTP status codes and fixed contract failure codes. Keep
the enablement flag set only for the authorized session and remove it
afterwards; never place literal credentials in the command line.

With an authorized read-only caller, also record the structured outcome from a
real `POST /v1/investigations` response (service auth token injected, never
echoed): `summary.status`/`failure.code`, `explanation.status`/`failure.code`
and explanation `failure.detail` only. Do not record raw provider bodies, API
keys, base URLs, prompts or session identifiers. Record observed HTTP status
only if actually captured (for example the gated live request check reports
the status code, or a runtime provider diagnostic event includes `http_status`
— see `docs/provider-diagnostics.md`); the summary response and fixed failure
detail do not include the numeric status, so if no diagnostic event status was
captured record the sanitized failure code and mark HTTP status unavailable.
If the investigator's own API returns HTTP 429, classify it as
local admission control (no model call), not provider rate limiting. For
OpenCode Go requests, `x-opencode-session` and the fixed application
User-Agent may be recorded as header-name evidence only; never record the
session value or Authorization value, and do not treat header presence as
provider selection or quota evidence.

Live verification of the issue #56 tool-call diagnostics is separate from this
provider diagnosis procedure and is currently **OPEN — NOT YET OBSERVED**; its
prerequisites, procedure and sanitized evidence rules are in
[`docs/provider-diagnostics.md#live-verification`](provider-diagnostics.md#live-verification).

### 4. Record template

| Field | Offline status here | Operator record |
| --- | --- | --- |
| Image identity (reference/digest/revision label) | Deployment evidence unavailable in this offline environment | Record from read-only image/pod inspection |
| Deployed pod configuration (env names/secret keys present) | Deployment evidence unavailable in this offline environment | Record presence booleans only; no values |
| Effective summary provider/model/resolution | Deployment evidence unavailable in this offline environment | Record `scripts/diagnose_provider.py` summary object |
| Effective explanation provider/model/resolution | Deployment evidence unavailable in this offline environment | Record `scripts/diagnose_provider.py` explanation object |
| Live HTTP status | Deployment evidence unavailable in this offline environment | Record numeric status only if actually observed; otherwise record unavailable |
| Sanitized failure category | Reproducible offline with local stubs | Record fixed failure code and explanation fixed detail only |
| Quota/entitlement/throttling cause | Unconfirmed hypothesis | Record separately as unconfirmed hypothesis; verify only with authorized provider-account evidence |
| Provider switch/retry/remediation performed | None; no such path exists | Record `none`; no automatic provider switch or remediation |

## Offline reproduction and validation

`tests/test_provider_diagnosis.py` reproduces the documented behaviour offline
using local loopback OpenAI-compatible stubs and injected fakes only (no live
network or credentials): provider selection and pair precedence for both
paths, `opencode` aliases and canonical base URL default, no cross-provider
fallback or automatic switch, path independence and unconfigured behaviour,
missing/invalid/none configuration, HTTP 401/403/429/400/500/501/503 mapping
for both paths with redaction and deterministic-field invariance, timeout and
shared-budget bounds, unavailable/connection failure, unexpected failure
sanitization, sanitized script output, and the offline evidence record in this
document.

Validation commands:

```bash
python3 -m pytest -q tests/test_provider_diagnosis.py
python3 -m pytest -q
python3 scripts/diagnose_provider.py
```

No existing source module, schema, fixture, existing test or existing
documentation was modified for this diagnosis. No provider switch, retry,
remediation or mutation path was added.

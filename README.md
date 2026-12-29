# AFK Run Investigator

Read-only investigation service for a single AFK run. It gathers required baseline source-linked evidence from a Gateway and configured AWX, applies deterministic decision rules, and returns a versioned JSON contract response. Optional LangChain-generated explanations explain the result, and an optional bounded read-only LangGraph loop may request allowlisted supplemental AWX inspections and drafts an advisory structured summary. Model output never chooses or changes deterministic fields.

**Documentation status:** The deterministic baseline investigation, bounded LangGraph loop and all four allowlisted supplemental inspection families are implemented; see `docs/graph-investigation.md` and `docs/awx-integration.md`.

**Boundary (ADR 0001/0002):** decision categories, recommended actions and failure stage are selected only by deterministic rules. Explanations and structured summaries are advisory; the contract pins `advisory_only: true` and `authorizes_action: false`. The service performs no AFK, AWX or Kubernetes mutations or recovery and executes no remediation actions; the only model-requested tools are allowlisted read-only AWX inspection templates, and required baseline evidence is collected deterministically.

## Key capabilities

- **Versioned JSON contract 1.0 / 1.1** (`src/afk_investigator/schemas/contract-1.0.schema.json`, `contract-1.1.schema.json`): strict request, response and error documents with schema + semantic validation (`afk_investigator.validate`). Requests/errors stay on 1.0; responses use 1.1 with a required versioned `summary` (`findings`, unconfirmed `hypotheses`, `next_checks`) and cited evidence IDs.
- **Bounded LangGraph investigation** (`docs/graph-investigation.md`): deterministic required baseline Gateway and configured AWX evidence, then a per-request in-memory, checkpoint-free LangGraph loop that may request only allowlisted read-only supplemental AWX job templates across the four implemented inspection families; bounded to at most 3 supplemental inspection tool launches (each launch is one allowlisted launch `POST`, bounded status polls up to `MAX_JOB_POLLS` and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`)), a 180-second hard deadline (effective within the shared request budget) and 50 evidence records. AWX job-event JSON is normalized into existing evidence contracts; failures are informational or partial, and model failure returns deterministic fields with `summary.status: "unavailable"`. Responses may also include the optional, backward-compatible `inspections` array of sanitized supplemental result envelopes. Structured summary diagnostics additionally report bounded cumulative tool-call counts (`tool_calls_requested`, `tool_calls_accepted`, `tool_calls_rejected`, `awx_inspection_launches_executed`) with allowlisted `tool_names` and specific `rejection_reasons` to distinguish no-tool models, rejected calls and failed inspections.
- **Deterministic rules** (`src/afk_investigator/rules.py`): pure-Python, priority-ordered rule table that computes `decision` and `failure_stage` from evidence, execution bindings, source states and uncertainties only. Explanation and summary output are never inputs.
- **FastAPI HTTP API** (`src/afk_investigator/api.py`): `POST /v1/investigations` for one `afk_run_id` and `GET /healthz`. Responses are validated against the contract before returning; the request entry point remains unchanged.
- **Read-only Gateway and AWX evidence**: GET-only Gateway and AWX job-evidence lookups with proven execution bindings and structured handling for missing, conflicting, ambiguous, failed, unavailable, timed-out and no-match evidence. Required baseline collection runs deterministically once per configured source; the bounded graph may request at most 3 supplemental inspection tool launches (allowlisted read-only AWX job templates), normalized from structured job-event JSON.
- **Shared request budget**: one monotonic 60-second default budget bounds required baseline collection, supplemental graph model/tools and optional explanation generation together. Partial source results are retained and failures degrade to structured states rather than failing the investigation.
- **Optional LangChain explanations**: OpenAI, OpenCode Go and OpenRouter providers via `ChatOpenAI` with no tools, no retries, output guardrails and structured fallback (`ok` / `failed` / `unknown`). Unconfigured explanations return a structured `unknown`/`not_configured` state.
- **Container and CI/CD**: multi-stage non-root image, PR build/test/smoke checks without publishing, immutable full-SHA GHCR tags on `main`, and validated semantic-version releases with digest-verified `latest` promotion.

## Repository layout

| Path | Purpose |
| --- | --- |
| `src/afk_investigator/` | Service package: `api.py`, `service.py`, `graph.py`, `gateway.py`, `awx.py`, `rules.py`, `budget.py`, `explanations.py`, `diagnostics.py`, `transport.py`, `validate.py`, `schemas/contract-1.0.schema.json`, `schemas/contract-1.1.schema.json`. |
| `tests/` | Pytest suite, including local stub-server tests, offline API-level LangGraph tests (`tests/test_graph.py`) and recorded `tests/fixtures/gateway/` and `tests/fixtures/awx/` fixtures. |
| `fixtures/valid/` | Valid request, error and response fixtures covering every decision category, source failure, no-match, unknown/not-established, conflicting, empty, explanation and contract-1.1 summary states. |
| `fixtures/invalid/` | Deliberately invalid fixtures used to verify rejection behavior. |
| `scripts/` | `generate_fixtures.py` (deterministic fixture generator), `diagnose_provider.py` (read-only offline provider diagnosis), `container-smoke.sh`, `container-publish-guard.sh`, `validate_release_tag.py`. |
| `docs/` | Contract, integration, deadline, explanation and container/release documentation; ADR in `docs/adr/`. |
| `.github/workflows/` | Reusable container build/test/smoke workflow plus PR, main-commit and release workflows. |
| `Dockerfile`, `.dockerignore` | Multi-stage image definition and build-context exclusions. |
| `pyproject.toml` | Package metadata, dependencies, console scripts and pytest configuration. |
| `GLOSSARY.md` | Domain language for AFK runs, executions, evidence, decisions and recommended actions. |

## Quick start and local development

Requires Python >= 3.9 (`pyproject.toml`); the container and CI use Python 3.11.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e . "pytest==8.4.2"
```

### Run the API

```bash
export AFK_GATEWAY_BASE_URL="https://gateway.internal.example"
export AFK_GATEWAY_TOKEN="..."  # inject from a secret store at runtime
export AFK_API_AUTH_TOKEN="..."  # required for POST /v1/investigations in production

# After `pip install -e .`, either:
afk-investigator-api
# or directly via uvicorn:
uvicorn afk_investigator.api:create_app --factory
# or the module-level app:
uvicorn afk_investigator.api:app
```

`afk-investigator-api` listens on `AFK_INVESTIGATOR_HOST` (default `127.0.0.1`) and `AFK_INVESTIGATOR_PORT` (default `8000`). The container starts `uvicorn afk_investigator.api:app --host 0.0.0.0 --port 8000`.

AWX job evidence is enabled with the AWX runtime variables below; when configured, it is part of the deterministic required baseline after Gateway execution bindings resolve the bound AWX job IDs. Without AWX configuration, only the Gateway is queried. To enable the bounded LangGraph summary model and optional allowlisted supplemental AWX inspections across the four implemented families (`cluster_overview`, `opencode_activity`, `opencode_runner`, `fastapi_gateway`), set `AFK_INVESTIGATION_PROVIDER` (`openai`, `opencode_go`, `openrouter`, `none`) and `AFK_INVESTIGATION_MODEL` plus the selected provider's existing `*_BASE_URL`/`*_API_KEY` runtime variables (`opencode_go` defaults `OPENCODE_GO_BASE_URL` to the canonical Go base URL and sends the required conversation-scoped `x-opencode-session` and fixed application User-Agent headers); `AFK_GRAPH_DEADLINE_SECONDS` configures the graph hard cap (default `180`). Each inspection family is exposed only when its trusted runtime configuration below is valid (AWX plus cluster context, database path, or FastAPI Gateway target values and a valid approved template identifier; `opencode_runner` requires AWX configuration). Without investigation model configuration, required baseline gathering still runs deterministically and the response summary is `unavailable`/`not_configured`. See `docs/graph-investigation.md` and `docs/awx-integration.md`.

### Example request and response outline

```bash
curl -sS -X POST http://127.0.0.1:8000/v1/investigations \
  -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $AFK_API_AUTH_TOKEN" \
  -d '{"afk_run_id": "run-2026-001"}'
```

`GET /healthz` returns HTTP 200 `{"status": "ok"}` without contacting any source
and is always exempt from authentication and admission limits.

The request body must contain only a non-empty, non-whitespace `afk_run_id` (max 256 characters):

```json
{"afk_run_id": "run-2026-001"}
```

API HTTP 200 responses are contract-1.1 response documents with a required versioned `summary` and `"schema_version": "1.1"`. The example below shows a failed-execution contract-1.1 response; because neither an explanation provider nor an investigation model is configured, it includes the structured `unknown`/`not_configured` explanation state and the `unavailable`/`not_configured` summary:

```json
{
  "schema_version": "1.1",
  "afk_run_id": "run-2026-001",
  "evidence": [
    {
      "evidence_id": "ev-gw-run",
      "source": "gateway",
      "source_link": "https://gateway.example.invalid/api/v1/afk/runs/run-2026-001",
      "identity": {
        "afk_run_id": "run-2026-001",
        "execution_id": null
      },
      "observed_at": "2026-12-18T03:37:00Z",
      "fact_kind": "run_outcome",
      "fact_state": "established",
      "fact_value": "merged"
    },
    {
      "evidence_id": "ev-awx-exec-1",
      "source": "awx",
      "source_link": "https://awx.example.invalid/api/v2/jobs/101/",
      "identity": {
        "afk_run_id": "run-2026-001",
        "execution_id": "exec-1"
      },
      "observed_at": "2026-12-18T03:37:00Z",
      "fact_kind": "execution_status",
      "fact_state": "established",
      "fact_value": "failed"
    },
    {
      "evidence_id": "ev-awx-exec-2",
      "source": "awx",
      "source_link": "https://awx.example.invalid/api/v2/jobs/102/",
      "identity": {
        "afk_run_id": "run-2026-001",
        "execution_id": "exec-2"
      },
      "observed_at": "2026-12-18T03:37:00Z",
      "fact_kind": "execution_status",
      "fact_state": "established",
      "fact_value": "succeeded"
    }
  ],
  "execution_bindings": [
    {
      "binding_id": "binding-1",
      "afk_run_id": "run-2026-001",
      "execution_id": "exec-1",
      "job_id": "job-101",
      "session_id": null,
      "status": "established",
      "source": "awx",
      "source_link": "https://awx.example.invalid/api/v2/jobs/job-101/",
      "evidence_ids": ["ev-awx-exec-1"]
    },
    {
      "binding_id": "binding-2",
      "afk_run_id": "run-2026-001",
      "execution_id": "exec-2",
      "job_id": "job-102",
      "session_id": null,
      "status": "established",
      "source": "awx",
      "source_link": "https://awx.example.invalid/api/v2/jobs/job-102/",
      "evidence_ids": ["ev-awx-exec-2"]
    }
  ],
  "failure_stage": {
    "status": "established",
    "value": "execution",
    "evidence_ids": ["ev-awx-exec-1"]
  },
  "decision": {
    "category": "failure_detected",
    "recommended_action": "inspect_failure",
    "advisory_only": true,
    "authorizes_action": false,
    "rule_id": "failure.detected",
    "basis_evidence_ids": ["ev-awx-exec-1"]
  },
  "source_states": [
    {"source": "gateway", "status": "answered_with_match"},
    {"source": "awx", "status": "answered_with_match"}
  ],
  "uncertainties": [],
  "summary": {
    "version": "1",
    "status": "unavailable",
    "findings": [],
    "hypotheses": [],
    "next_checks": [],
    "failure": {
      "code": "not_configured",
      "detail": "The investigation model is not configured."
    }
  },
  "explanation": {
    "text": "Explanation unavailable: The explanation provider is not configured. Deterministic evidence and advisory decision are unchanged.",
    "status": "unknown",
    "failure": {
      "code": "not_configured",
      "detail": "The explanation provider is not configured."
    }
  }
}
```

When supplemental inspections run, responses may also include the optional backward-compatible `inspections` array of sanitized supplemental result envelopes (`status`, `target`, `observed_at`, `evidence`, `warnings`). See `docs/contract.md` for every field and value constraint.

### Validate fixtures

```bash
# After `pip install -e .`:
afk-investigator-validate fixtures/valid

# Without installing (PYTHONPATH form shown in docs):
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid/*.json

# Confirm the intentionally invalid fixtures are rejected (expected nonzero exit):
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/invalid/*.json
```

Directory arguments are supported; the CLI exits nonzero if any file is invalid. `--kind {request,response,error}` can force the document kind when auto-detection is not desired. Validation runs JSON Schema checks (including formats) and, for responses, semantic checks: run identity consistency, unique evidence/binding IDs, valid evidence references, one state per source, and deterministic equality of `decision` and `failure_stage`. Responses are dispatched by `schema_version` to the contract-1.0 or 1.1 schema; for 1.1, `summary.findings[].evidence_ids` must cite evidence present in the response and every hypothesis must be explicitly unconfirmed. Citation validation is referential only: it checks that cited IDs exist in the response, not that the evidence supports the claim (summary claims are not fact-checked). Summary text is advisory, unverified and never changes deterministic decisions or failure stages.

### Run tests

```bash
python3 -m pytest -q
```

Tests use local stub HTTP servers on `127.0.0.1`, recorded fixtures and injected transports/clocks; no live credentials are required.

## Configuration

All configuration is supplied at runtime through environment variables (or explicitly injected config/generator objects in tests and embedders). Nothing is committed or hardcoded.

### Gateway

| Variable | Meaning |
| --- | --- |
| `AFK_GATEWAY_BASE_URL` | Gateway base URL. Must be `http`/`https` with no userinfo, query or fragment; a trailing `/` is normalized away. Missing/invalid configuration produces a structured `failed` Gateway source state with no request. |
| `AFK_GATEWAY_TOKEN` | Bearer credential. Sent only in the `Authorization` header; never returned, logged or included in errors or source links. |

The Gateway per-source timeout defaults to 5 seconds (`GatewayConfig.timeout_seconds`, injectable; no environment variable). The effective timeout is `min(configured_source_timeout, remaining_shared_budget)`.

### AWX

| Variable | Meaning |
| --- | --- |
| `AFK_AWX_BASE_URL` | AWX API base URL. Must be `http`/`https` with no userinfo, query or fragment; trailing `/` normalized, optional path prefix preserved. |
| `AFK_AWX_TOKEN` | Bearer credential. Sent only in the `Authorization` header; never returned, logged or included in errors or source links. |
| `AFK_AWX_TIMEOUT_SECONDS` | Optional positive float per-source timeout; defaults to `5`. Invalid or non-positive values use the default. |
| `AFK_AWX_CLUSTER_CONTEXT` | Explicit configured public-cluster context exposing `cluster_overview` (configured template); never model-supplied. |
| `AFK_AWX_OPENCODE_DATABASE_PATH` | Trusted absolute database path for `opencode_activity` (configured template); required to expose `opencode_activity`; never model-supplied. |
| `AFK_AWX_FASTAPI_GATEWAY_URL`, `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE`, `AFK_AWX_FASTAPI_GATEWAY_POD` | Trusted FastAPI Gateway target values for `fastapi_gateway` (configured template); all three required to expose the tool; never model-supplied. |
| `AFK_AWX_KUBERNETES_TEMPLATE_ID`, `AFK_AWX_OPENCODE_ACTIVITY_TEMPLATE_ID`, `AFK_AWX_OPENCODE_RUNNER_TEMPLATE_ID`, `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID` | Trusted positive AWX template IDs for each read-only inspection. Required per family. Missing, invalid or duplicate IDs disable the affected tools. |

If neither `AFK_AWX_BASE_URL` nor `AFK_AWX_TOKEN` is set, AWX is not queried and no `awx` entry is added to `source_states`. Partial or invalid AWX configuration (for example, a base URL without a token) is treated as an explicit `failed` AWX source state rather than silently omitted.

Per-family exposure conditions: `cluster_overview` requires AWX plus `AFK_AWX_CLUSTER_CONTEXT`; `opencode_activity` requires AWX plus `AFK_AWX_OPENCODE_DATABASE_PATH`; `opencode_runner` requires AWX and its configured template ID; `fastapi_gateway` requires AWX plus `AFK_AWX_FASTAPI_GATEWAY_URL`, `AFK_AWX_FASTAPI_GATEWAY_NAMESPACE`, `AFK_AWX_FASTAPI_GATEWAY_POD` and a valid approved `AFK_AWX_FASTAPI_GATEWAY_TEMPLATE_ID`. All trusted inspection targets and template identifiers come from runtime configuration (or `AwxConfig`/`create_app(...)` injection in tests) and are never supplied by the model; see [`docs/awx-integration.md`](docs/awx-integration.md) and [`docs/graph-investigation.md`](docs/graph-investigation.md). The FastAPI Gateway playbook suppresses raw probes, metrics, pod logs and intermediate facts with `no_log` and emits only its sanitized, bounded final task; see the deployment notes in [`docs/awx-integration.md`](docs/awx-integration.md#deploying-the-updated-fastapi-gateway-playbook-to-awx).

### Shared request budget

| Variable | Meaning |
| --- | --- |
| `AFK_INVESTIGATION_DEADLINE_SECONDS` | Positive finite whole-request budget in seconds; defaults to `60`. Invalid, non-finite, zero or negative values fall back to `60`. |
| `AFK_GRAPH_DEADLINE_SECONDS` | Positive finite hard cap for the bounded LangGraph model/tool loop in seconds; defaults to `180`. Invalid, non-finite, zero or negative values fall back to `180`. |

One budget is created when a request is accepted and reused for required baseline Gateway/AWX collection, the optional bounded graph supplemental inspections and any later explanation step; starting a source or model/tool call never resets the deadline. The effective graph deadline is the smaller of the remaining shared request budget and the graph hard cap (180 seconds), and the loop can finish earlier. Required baseline Gateway and configured AWX job evidence is collected deterministically before model-directed work, regardless of whether an investigation model is configured. When an investigation model is configured, it may request only allowlisted read-only supplemental AWX job templates within the limit of 3 supplemental inspection tool launches (each launch is one allowlisted launch `POST`, bounded status polls up to `MAX_JOB_POLLS` and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`)); AWX job-event JSON is normalized into existing evidence contracts, failures are informational or partial, and sanitized result envelopes are returned in the optional `inspections` array. When the deadline expires, pending work is cancelled, unfinished sources become structured `timed_out` states, and a contract-valid response is still returned. Sources that failed or timed out contribute `uncertainties`; evidence from any successful source is retained. No retries are issued.

### Explanation providers

| Variable | Meaning |
| --- | --- |
| `AFK_EXPLANATION_PROVIDER` | Provider selector: `openai`, `opencode_go`, `openrouter` or `none`. Normalization strips whitespace, lowercases, maps hyphens/spaces to underscores, maps `opencode` to `opencode_go`, and treats empty/`disabled`/`off` as `none`. |
| `AFK_EXPLANATION_MODEL` | Model identifier supplied at runtime; required when a provider is selected. |
| `OPENAI_BASE_URL` | OpenAI-compatible API base URL (`http`/`https`, no userinfo, query or fragment); required for `openai`. |
| `OPENAI_API_KEY` | OpenAI runtime API key; never committed, returned or logged. |
| `OPENCODE_GO_BASE_URL` | OpenCode Go API base URL; optional, defaults to the canonical Go URL `https://opencode.ai/inference/go/openai/v1` and overrides it for local stubs/proxies. |
| `OPENCODE_GO_API_KEY` | OpenCode Go runtime API key; never committed, returned or logged. |
| `OPENROUTER_BASE_URL` | OpenRouter API base URL; required for `openrouter`. |
| `OPENROUTER_API_KEY` | OpenRouter runtime API key; never committed, returned or logged. |

Explanation behavior:

- **Unconfigured:** when none of the eight explanation variables is present (and no config/generator is injected), no explanation model or provider call is made and the response includes `explanation.status: "unknown"` with `failure.code: "not_configured"`; deterministic fields and evidence are unchanged. A separately configured bounded graph investigation model may still call its provider; see the investigation model section below and `docs/graph-investigation.md`.
- **Any explanation variable present:** provider resolution runs. Explicit `none` (or `disabled`/`off`, or an empty value), or explanation variables present without `AFK_EXPLANATION_PROVIDER`, yields `unknown`/`not_configured`. An unrecognized provider or a missing/invalid model, base URL or API key yields `failed`/`invalid_configuration` rather than failing the investigation.
- **Configured attempt:** the deterministic response is computed and validated first, then a deep copy is given to the explanation generator with the same shared budget. `ChatOpenAI` is built with the configured `base_url`, `api_key`, `model`, `temperature=0`, `max_retries=0`, no bound tools and a timeout equal to the remaining budget; the call is also bounded with `asyncio.wait_for` and cancelled at the deadline. If no budget remains, the model is not called and the explanation is `unknown`/`deadline_exceeded`.
- **OpenCode Go client contract:** `opencode_go` remains explicit opt-in through `AFK_EXPLANATION_PROVIDER` (or the `opencode` alias) for explanations and `AFK_INVESTIGATION_PROVIDER` (or the `opencode` alias) for the bounded LangGraph summary, with no new configuration mechanism or runtime policy gate. Both paths reuse the shared transport helpers and request builder in `src/afk_investigator/transport.py` and the shared provider configuration resolver. Every explanation and summary request uses the configured OpenCode Go API key as a Bearer token, sends `x-opencode-session` with a fresh opaque random session ID scoped to one model conversation (one explanation generation request and its retries, or one bounded LangGraph investigation across its model turns and retries; summary and explanation conversations for the same investigation get distinct IDs, separate investigations or explanation requests never share an ID, and it is never a global constant; never returned or logged), sends the fixed application User-Agent `langchain-afk-investigator/<version>`, and targets the canonical Go base URL `https://opencode.ai/inference/go/openai/v1` (resolving to `/inference/go/openai/v1/chat/completions`; `OPENCODE_GO_BASE_URL` can override it for local stubs/proxies). API keys, base URLs, raw provider errors and session values are never returned or logged, and summary output echoing a credential or session is rejected as a policy violation. OpenAI and OpenRouter explanation and summary request headers and behavior are unchanged, and no conversation session identifier is minted for them or for summary models without a valid OpenCode Go configuration. OpenCode Go is limited to the subscriber's internal use, is subject to OpenCode abuse monitoring and enforcement, and account/API-key/credential sharing with third parties without written approval is prohibited; the deployment owner should review `docs/explanations.md#opencode-go-client-requirements-and-deployment-terms` before enabling it.
- **Provider fallback:** authentication failures, rate limits, provider errors, transport failures, timeouts, empty/malformed output and policy violations all become structured failure explanations with fixed sanitized details; the deterministic response fields remain unchanged. Provider base URLs and API keys are never returned or logged, and third-party HTTP client logging is suppressed during model calls. Bounded structured runtime diagnostic events (correlation ID, failure category, numeric HTTP status when available, and bounded tool-call metadata including requested/accepted/rejected counts, executed AWX inspection launch counts, allowlisted tool names, specific rejection reasons and per-rejection detail when applicable) are described in [`docs/provider-diagnostics.md`](docs/provider-diagnostics.md); effective provider selection, failure mapping and the safe read-only verification procedure are in [`docs/provider-diagnosis.md`](docs/provider-diagnosis.md).
- **Failure codes:** `not_configured`, `invalid_configuration`, `credential_rejected`, `rate_limited`, `provider_error`, `unavailable`, `timed_out`, `deadline_exceeded`, `empty_output`, `malformed_output`, `policy_violation`, `decision_mismatch`, `action_claim`, `tool_call_rejected`, `ungrounded_output`, `unexpected_error`.
- **Response shape:** `explanation` has `text`, optional `provider`/`model`, and `status` (`ok`, `failed` or `unknown`). `failure` (`code`, `detail`) is required for `failed`/`unknown` and forbidden for `ok`. API responses always include `status`; the schema also allows the explanation slot to be absent or `null` and accepts a status-less explanation object for backward compatibility (see `docs/explanations.md` and the contract schema).

### Investigation model (bounded LangGraph)

| Variable | Meaning |
| --- | --- |
| `AFK_INVESTIGATION_PROVIDER` | Provider selector: `openai`, `opencode_go`, `openrouter` or `none`, normalized like the explanation provider. |
| `AFK_INVESTIGATION_MODEL` | Model identifier supplied at runtime; required when a provider is selected. |

The investigation model reuses the selected provider's existing `*_BASE_URL` and `*_API_KEY` variables (`OPENAI_*`, `OPENCODE_GO_*`, `OPENROUTER_*`), read only at runtime and never returned or logged. For `opencode_go`, the shared transport (`src/afk_investigator/transport.py`) and shared provider resolver default `OPENCODE_GO_BASE_URL` to the canonical Go base URL `https://opencode.ai/inference/go/openai/v1` (explicit values keep their override semantics for local stubs/proxies), sends the configured Go API key as a Bearer token, sends `x-opencode-session` with one stable opaque session ID per summary conversation across its model turns and retries (distinct from explanation conversations for the same investigation and from other investigations, never a global constant, never returned or logged), and sends the fixed application User-Agent `langchain-afk-investigator/<version>`; summary output that echoes a credential or the session is rejected as a policy violation. OpenAI and OpenRouter summary headers and behavior are unchanged, no conversation session identifier is minted for them or a summary model without a valid OpenCode Go configuration, and explanation and summary variables remain independent. OpenCode Go deployment terms are described in `docs/explanations.md#opencode-go-client-requirements-and-deployment-terms`; OAuth/browser login, Codex SDK integration and ChatGPT subscription auth are out of scope. Setting either `AFK_INVESTIGATION_PROVIDER` or `AFK_INVESTIGATION_MODEL` enables the bounded LangGraph supplemental-inspection loop and summary model; when neither is present, required baseline deterministic investigation runs and the response summary is `unavailable`/`not_configured`. Explicit `none`, or an unset provider when only `AFK_INVESTIGATION_MODEL` is set, yields `not_configured`; an unrecognized provider or missing/invalid model, base URL or API key yields `invalid_configuration`. Model/provider failures, timeouts, malformed or ungrounded summaries and rejected tool calls mark `summary.status: "unavailable"` with a fixed sanitized failure while the deterministic baseline investigation is returned unchanged. Required baseline evidence is always gathered before model selection; the model may request only allowlisted read-only supplemental AWX job templates, and supplemental failures remain informational or partial. The model receives only sanitized baseline and supplemental evidence, bindings, source states, uncertainties, tool status/warnings and allowlisted tool metadata: never credentials, raw source or event bodies, raw sensitive logs, Secret data or exception text. See `docs/graph-investigation.md` for architecture, limits, implemented inspection families and tests. Bounded structured runtime diagnostics for summary and explanation calls — including cumulative tool-call counts (requested, accepted, rejected), executed AWX inspection launch counts, allowlisted tool names and specific rejection reasons for summary events — are documented in [`docs/provider-diagnostics.md`](docs/provider-diagnostics.md); provider selection/precedence, failure mapping and the safe read-only verification procedure are in [`docs/provider-diagnosis.md`](docs/provider-diagnosis.md).

### Service process settings

| Variable | Meaning |
| --- | --- |
| `AFK_INVESTIGATOR_HOST` | Host for the `afk-investigator-api` console entry; default `127.0.0.1`. |
| `AFK_INVESTIGATOR_PORT` | Port for the `afk-investigator-api` console entry; default `8000`. |

### Request admission for `POST /v1/investigations`

Application middleware enforces admission before body parsing or source/model
work; `GET /healthz` is exempt. Unauthorized requests get bounded HTTP 401
(`WWW-Authenticate: Bearer`, fixed `Authentication required.` error) with no
credential echo; excess authorized requests get bounded HTTP 429 with
`Retry-After` and a fixed error. Credentials are compared with
`hmac.compare_digest` and never logged. Tests/embedders can inject
`create_app(admission_config=AdmissionConfig(...))` (which hides the token from
`repr`).

| Variable | Meaning |
| --- | --- |
| `AFK_API_AUTH_TOKEN` | API bearer token required for `POST /v1/investigations`. When unset, authentication is disabled with a warning for backward compatibility; production deployments **must** set a non-empty secret from a secret store. |
| `AFK_API_RATE_LIMIT_REQUESTS` | Max authorized requests per fixed window per process; positive integer, default `60`. |
| `AFK_API_RATE_LIMIT_WINDOW_SECONDS` | Rate-limit window seconds; positive number, default `60`. |
| `AFK_API_MAX_CONCURRENT_REQUESTS` | Max in-flight investigations per process; positive integer, default `4`. |
| `AFK_API_QUEUE_TIMEOUT_SECONDS` | Bounded wait for a concurrency slot before 429; non-negative number, default `0` (reject immediately). |

Limits are per process/worker. For multi-worker or multi-replica deployments,
configure matching rate/connection limits at the existing trusted ingress or
reverse proxy, terminate TLS there, forward `Authorization` without logging it,
exempt `/healthz` from ingress auth/rate limits, and keep
`AFK_API_AUTH_TOKEN` enabled as defense in depth. Never bake credentials into
images, build args or committed environment files. See
`docs/gateway-integration.md`.

## Deterministic decisions and explanation guardrails

The rule table is evaluated in priority order and the first matching rule wins. `basis_evidence_ids` is always sorted and de-duplicated, so evaluation is repeatable and independent of input list order.

| Priority | `rule_id` | Category | Recommended action |
| --- | --- | --- | --- |
| 1 | `conflict.fail_closed` | `conflicting_evidence` | `manual_review` |
| 2 | `unsupported.fail_closed` | `unknown` | `manual_review` |
| 3 | `failure.detected` | `failure_detected` | `inspect_failure` |
| 4 | `execution.timed_out` | `execution_timed_out` | `inspect_timeout` |
| 5 | `source.unavailable` | `insufficient_evidence` | `collect_missing_evidence` |
| 6 | `evidence.unresolved` | `unknown` | `manual_review` |
| 7 | `source.no_match` | `insufficient_evidence` | `collect_missing_evidence` |
| 8 | `execution.in_progress` | `execution_in_progress` | `monitor_execution` |
| 9 | `no_failure.clean` | `no_failure_detected` | `no_action` |
| 10 | `unknown.fail_closed` | `unknown` | `manual_review` |

A failed execution remains failed even if a later execution recovers the run. A no-match is never reported as `no_failure_detected`. Conflicting, ambiguous, malformed or unsupported evidence fails closed. The validator recomputes both `decision` and `failure_stage` from response evidence and rejects responses that disagree or claim a clean outcome over conflicting evidence.

Explanation guardrails:

- The model is prompted to explain only the supplied deterministic JSON as plain text, with no invented facts, evidence IDs, source links, statuses or action claims.
- Output is rejected (`failed` with the corresponding code) for tool/function calls (`tool_call_rejected`), empty or malformed/oversized/JSON-structured output (`empty_output`, `malformed_output`), contradicting or overriding deterministic fields (`decision_mismatch`), claiming or implying an action was taken/authorized (`action_claim`), or referencing `ev-...` IDs/URLs not present in the supplied evidence (`ungrounded_output`). Output longer than 8000 characters is rejected as `malformed_output`, not truncated. Negated statements such as "No action has been taken" are allowed.
- Explanation output is validated against the response contract and a safe structured fallback is used if needed. Deterministic fields are snapshotted and restored defensively; only the `explanation` field is populated from the generator's output.
- The model has no tools, no write access and no retry loop. `advisory_only` remains `true` and `authorizes_action` remains `false`.

## Read-only and no-mutation guarantees

- Gateway issues two read-only GET lookups per investigation: `GET <base>/api/v1/afk/runs/<encoded afk_run_id>` for canonical run metadata (`data.run`, including `outcome_status`) and `GET <base>/api/v1/afk/executions/runs/<encoded afk_run_id>` for execution bindings (`binding_id`, `awx_job.job_id`, external session attribution, outcome, stage and failure fields). Both expect the shared `{"status": "ok", "data": ...}` envelope. AWX resolves bound job IDs only from those Gateway bindings and then issues `GET <base>/api/v2/jobs/?id__in=<comma-separated bound job IDs>` (never `afk_run_id`, `extra_vars__*` or `search` filters), verifying each returned job `id` against its binding and parsing `json.loads(extra_vars)` to require the requested `afk_run_id`; AWX `status` becomes execution evidence whose `execution_id` is the Gateway `binding_id` and whose session binding comes from Gateway session IDs. Watcher jobs carrying `afk_run_id` in `extra_vars` are not execution bindings. AWX may follow validated same-origin job-list `next` pages that preserve the exact `id__in` filter, up to the `MAX_JOB_PAGES` (`10`) and `MAX_JOB_RECORDS` (`50`) caps within the shared request budget, failing closed if pagination is unsafe or incomplete. Required baseline collection makes one Gateway lookup and, when configured, one dependent AWX lookup. Supplemental inspections launch only allowlisted read-only AWX job templates — at most 3 supplemental inspection tool launches per investigation, each consisting of one launch `POST`, bounded status polls up to `MAX_JOB_POLLS` and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`) — and normalize structured AWX job-event JSON into existing evidence contracts. Sanitized result envelopes are also returned in the optional backward-compatible `inspections` array.
- Gateway and AWX job-evidence lookups are GET-only; supplemental AWX template launches are restricted to the approved read-only allowlist. There is no code path for AFK, AWX or Kubernetes mutation, remediation, retry, cancellation, deployment or recovery.
- `afk_run_id` is percent-encoded (path segments also encode dots) and caller input cannot supply a URL, path, header, credential, HTTP method, template ID or target.
- Redirects are not followed and environment proxies are ignored (`follow_redirects=False`, `trust_env=False`) so bearer tokens cannot be forwarded elsewhere.
- Source links are constructed only from the configured base URL and encoded identifiers; upstream pagination `next` links are accepted only after strict same-origin, expected-endpoint and bound-job `id__in` filter validation (never when unsafe or cross-origin) and never become source links.
- The explanation model receives no tools and cannot authorize or perform actions. The bounded graph model may request only allowlisted read-only supplemental AWX inspections and likewise never authorizes or performs remediation.

## Container and CI/CD

### Container image

The root `Dockerfile` is a multi-stage build on `python:3.11-slim` pinned by digest (`python:3.11-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34`):

- **Builder stage:** copies only `pyproject.toml` and `src/`, creates `/opt/venv` and installs the project with its exact-pinned dependencies (including LangChain/LangGraph) using the base image's bundled `pip`.
- **Runtime stage:** copies only `/opt/venv`, creates and runs as non-root user `10001:10001` (`investigator`), sets `WORKDIR /app`, exposes port `8000`, and starts `uvicorn afk_investigator.api:app --host 0.0.0.0 --port 8000`.
- The image contains no credentials, API keys, model secrets or repository metadata. `.dockerignore` excludes `.git`, `.status`, `.worktrees`, `.opencode`, `.env`, `.env.*`, keys/certificates, SSH/AWS/Netrc material, caches, tests, fixtures, docs, workflows, scripts and Markdown files from the build context.
- Starting the image without runtime credentials is supported; `GET /healthz` returns HTTP 200 `{"status":"ok"}`.

### Shared build/test/smoke workflow

`.github/workflows/container-build-test.yml` is triggered only by `workflow_call` and is the single definition used by PR, main and release runs. Inputs are `ref`, `revision`, optional `version`, `publish` (default `false`) and `tags`; outputs are `digest` and `image_tags`. In order, one job:

1. Checks out `inputs.ref` with `persist-credentials: false`.
2. Sets up Python 3.11, installs the project and pinned `pytest==8.4.2`, and runs `python -m pytest -q`.
3. Builds `afk-investigator:ci` locally exactly once from `Dockerfile` with OCI labels `org.opencontainers.image.revision=<inputs.revision>` and `org.opencontainers.image.source=<github.server_url>/<github.repository>`, plus `org.opencontainers.image.version=<inputs.version>` when a version is provided (release runs pass `vMAJOR.MINOR.PATCH`).
4. Runs `bash scripts/container-smoke.sh afk-investigator:ci`.
5. Only after tests, build and smoke pass in the same job, and only when `inputs.publish` is true, logs in to GHCR, runs the immutability guard and publishes from that same smoke-tested image.

The reusable workflow declares no `permissions` and references no `secrets.*`; it inherits the caller's `GITHUB_TOKEN` permissions. All GitHub Actions in the reusable and release workflows are pinned to full 40-character commit SHAs, the Python base image is pinned by digest, and Python runtime dependencies and test tooling are exact-pinned (`pyproject.toml` uses `==` pins; CI installs `pytest==8.4.2`). Registry login uses `docker/login-action@c94ce9fb468520275223c153574b00df6fe4bcc9` (v3, pinned by full commit SHA) with `ghcr.io`, `github.actor` and the built-in short-lived `github.token` (no long-lived PAT or repository secret). No credentials are passed as build arguments or baked into the image.

**Single-build, smoke-tested artifact guarantee:** the publish step never rebuilds. It tags the local `afk-investigator:ci` image for each requested tag, verifies with `docker image inspect` that the image ID is unchanged and the revision label matches `inputs.revision`, pushes each tag, verifies every push reports the same `sha256` digest (failing closed on missing or disagreeing digests), verifies the image was unchanged during publication, and writes `digest=<sha256:...>` to `$GITHUB_OUTPUT`.

### Pull request workflow

`.github/workflows/pr-container.yml` triggers only on `pull_request` (never `pull_request_target` or `push`), declares only `permissions: contents: read`, and calls the shared workflow with `ref`/`revision` set to `${{ github.event.pull_request.head.sha }}` and `publish: false`. It has no registry login, no push, no `packages: write`, no `secrets.*` references and no build/test steps of its own. Fork PRs follow the same path without registry credentials; PR builds never create or move `latest` or version tags. PR checks cover tests, build and smoke; the immutability guard and publish steps are skipped (`publish: false`), and on publish-enabled runs failures in the guard or publish steps fail the job.

### Main commit publishing workflow

`.github/workflows/main-container.yml` triggers only on `push` to `main`, with `permissions: contents: read` and `packages: write`, and concurrency keyed to repository + commit SHA (`cancel-in-progress: false`). It calls the shared workflow with `ref` and `revision` set to `${{ github.sha }}` and `tags: ghcr.io/${{ github.repository }}:${{ github.sha }}`. It publishes only the immutable full 40-character commit SHA tag and never creates or moves `latest`, branch aliases or version tags.

### Release workflow, tag validation and `latest` promotion

`.github/workflows/release-container.yml` is the only workflow that creates semantic-version tags or moves `latest`. It triggers on all tag pushes (`tags: ["**"]`), serializes per tag with `cancel-in-progress: false`, and runs:

1. **`validate`** (`permissions: contents: read`): checks out the tagged commit with full history (`fetch-depth: 0`, `persist-credentials: false`) and fetches `origin/main`. It extracts the validator from the trusted `origin/main` tree via `git show origin/main:scripts/validate_release_tag.py` into a temporary runner path and runs that copy with `--repo .`, rather than executing code from the tagged checkout. The validator accepts only stable semantic-version tags matching `^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$` (no leading zeros, pre-release suffixes such as `-rc.1`/`-beta`, or build metadata such as `+build`) and uses `git merge-base --is-ancestor` to verify the tagged commit is reachable from `origin/main`. Malformed or off-main tags fail before any build or publish.
2. **`build-test-publish`** (`needs: validate`; `contents: read`, `packages: write`): calls the shared workflow with `publish: true`, `ref`/`revision` set to `${{ github.sha }}`, `version` set to `${{ github.ref_name }}`, and `tags: ghcr.io/${{ github.repository }}:${{ github.ref_name }}`. Tests, local build, smoke check and guard run before publishing only the versioned tag (never `latest`) from the smoke-tested image; the image records the release tag in its `org.opencontainers.image.version` label and the published digest is exposed as a workflow output.
3. **`promote-latest`** (`needs: build-test-publish`; `permissions: packages: write` only): serialized across all release tags by a job-level concurrency group keyed repository-wide (`release-promote-latest-${{ github.repository }}`, `cancel-in-progress: false`) while independent release builds still run per tag. It logs in to GHCR with the built-in actor/token, reads the published digest (or resolves the digest of the existing versioned image on an idempotent retry where republishing was skipped), verifies the digest format and that the versioned tag resolves to that digest, then verifies version ordering before changing `latest`: if `latest` is absent promotion proceeds; if it already has the same digest the rerun succeeds idempotently without recreating the tag; otherwise the existing `latest` image's `org.opencontainers.image.version` label is compared with the candidate using numeric semver ordering, and an older candidate fails nonzero without changing `latest` (a missing/malformed label or inspect error fails closed; an equal version is allowed). It then runs the digest-preserving copy `docker buildx imagetools create -t ghcr.io/<owner>/<repo>:latest --prefer-index=false ghcr.io/<owner>/<repo>@<digest>` and verifies `latest` resolves to the exact same digest. A missing, invalid or mismatched digest fails promotion.

### Immutability guard

`scripts/container-publish-guard.sh` runs after tests/smoke and GHCR login, before any push. Given `--revision` and one or more tags, it inspects each tag's `org.opencontainers.image.revision` label via `docker buildx imagetools inspect --format '{{json .Image}}'`:

- Tag absent: added to `push_tags`, `should_publish=true`.
- Tag exists with the same revision: skipped idempotently (`skip_tags`), not republished.
- Tag exists with a different revision, no revision label, or inspect fails unexpectedly: exits nonzero and emits no push tags; a batch with any conflicting tag publishes nothing.
- Writes `should_publish`, `push_tags` and `skip_tags` to `GITHUB_OUTPUT` (or stdout without it).

## Testing and validation

```bash
# Repository test suite (uses pythonpath = ["src"], testpaths = ["tests"] from pyproject.toml)
python3 -m pytest -q

# Offline API-level bounded LangGraph tests
python3 -m pytest -q tests/test_graph.py

# Fixture validation
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
# or after `pip install -e .`:
afk-investigator-validate fixtures/valid

# Local container build and smoke check (no credentials required)
docker build --file Dockerfile --tag afk-investigator:ci .
bash scripts/container-smoke.sh afk-investigator:ci
# Optional host port (default 18080):
bash scripts/container-smoke.sh afk-investigator:ci 18080
```

- `scripts/container-smoke.sh` runs the image detached with no credential environment variables, polls `GET http://127.0.0.1:<port>/healthz` until HTTP 200 with JSON `{"status":"ok"}`, prints container logs on failure, and always removes the container. Optional script variables: `CONTAINER_SMOKE_TIMEOUT_SECONDS` (positive integer, default `30`) and `CONTAINER_SMOKE_POLL_INTERVAL_SECONDS` (positive number, default `1`).
- The optional live-provider test in `tests/test_explanations.py::test_optional_live_provider_explanation_check` is skipped unless `AFK_EXPLANATION_LIVE_TEST=1` and a valid runtime provider configuration (`AFK_EXPLANATION_PROVIDER`, `AFK_EXPLANATION_MODEL`, the selected provider's `*_BASE_URL` and `*_API_KEY`) are present. All other explanation tests use local OpenAI-compatible stubs and fake chain hooks.
- Gateway and AWX tests use recorded fixtures served by local stub HTTP servers/transports and injected clocks; no live credentials are used. Live verification checks are gated behind `AFK_GATEWAY_LIVE_TEST=1` (`tests/test_gateway_live.py`) and `AFK_AWX_LIVE_TEST=1` plus valid AWX/Gateway runtime configuration (`tests/test_awx.py`, verifying bound jobs 18040/18042 on `01MA67RHF2B43E3TCM9EM43WRJ` and excluding watchers 18041/18043).
- `scripts/validate_release_tag.py` can be run locally against a tag and commit SHA (`--tag`, `--sha`, `--main-ref`, `--repo`, or `GITHUB_REF_NAME`/`GITHUB_SHA` defaults) to check the stable semver format and main ancestry.

## Security notes

- **Secret redaction:** Gateway, AWX and provider tokens/API keys are read only from runtime configuration, excluded from config `repr`, used only in the `Authorization` header (for Gateway/AWX), and never placed in response bodies, contract errors, source links, uncertainty details, logs or exception text. Logs contain fixed messages; raw upstream bodies, exception text and stack traces are never copied into results or errors.
- **URL safety:** Base URLs with userinfo, query or fragment are rejected. Redirects are not followed and environment proxies are ignored. Source links are built only from configured base URLs and encoded identifiers.
- **Bounded input, admission and errors:** `POST /v1/investigations` requires `Authorization: Bearer <AFK_API_AUTH_TOKEN>` when configured; missing or wrong credentials return bounded HTTP 401 `invalid_request`/`rejection` (`Authentication required.`, `WWW-Authenticate: Bearer`) before body parsing or any Gateway/AWX/model request, and the token/header is never logged or echoed. Rate or concurrency overflow returns bounded HTTP 429 with `Retry-After` (`Rate limit exceeded.` or `Too many concurrent requests.`) without contacting sources; `GET /healthz` is exempt. Request bodies are capped at 64 KiB (`MAX_REQUEST_BODY_BYTES`) and oversized bodies get HTTP 413 with `invalid_request`/`body_too_large`. Upstream Gateway/AWX response bodies are streamed with configurable finite caps (`AFK_GATEWAY_MAX_RESPONSE_BYTES` / `AFK_AWX_MAX_RESPONSE_BYTES`, default 1 MiB) and oversized responses fail closed with sanitized errors. Malformed JSON, invalid UTF-8, duplicate JSON object keys and non-standard constants get HTTP 400; schema failures and unexpected query parameters get HTTP 422. Unknown paths and trailing-slash mismatches get HTTP 404 `not_found` (redirects are disabled, fixed message `Resource not found.`), and wrong methods get HTTP 405 `invalid_request` rejection with the fixed message `Method not allowed.`; neither reflects request paths or query input. Rejection details are bounded to 20 entries (`MAX_REQUEST_DETAILS`) and field names truncated to 64 characters. API docs/OpenAPI/Swagger/ReDoc endpoints are disabled. Unexpected failures return HTTP 500 `internal_error` with the fixed message `Internal server error.` and no internal detail. Missing, malformed, unauthorized or admission-rejected input makes zero Gateway/AWX/model requests; unknown paths and wrong methods also make zero source requests.
- **Error documents:** contract `error.code` is one of `invalid_request`, `unsupported_schema_version`, `not_found`, `internal_error`; `kind` is `rejection` or `error`; only optional `afk_run_id` and bounded `details[]` (`field`, `issue`) are allowed. Extra fields such as raw stack traces are rejected by the schema.
- **Fork-safe workflows and least privilege:** PR workflow runs only on `pull_request` with `contents: read`, no registry credentials, no publish and no repository secrets. Main/release workflows receive `packages: write` only where publishing requires it; promotion has only `packages: write`. Checkout uses `persist-credentials: false`; publish guards verify immutability; release validation executes only the validator from trusted `origin/main`; no `continue-on-error` or publish-before-test paths exist.
- **No credential-bearing image:** The Dockerfile has no secret `ARG`/`ENV` values and copies only `pyproject.toml`, `src/`, and the built virtual environment; `.dockerignore` excludes credential material.

## Limitations and out of scope

- **Advisory only:** investigations never mutate AFK, AWX or Kubernetes state, never execute remediation or recovery, and never grant the explanation model tools or write access. The bounded graph model may request only allowlisted read-only supplemental AWX inspection templates. `authorizes_action` is always `false`.
- **One run per request:** the only request input is a single `afk_run_id`; there is no batch or listing API and no caller-supplied URL, header, credential or query parameters.
- **Read-only, bounded lookups:** Gateway and AWX job-evidence lookups are GET-only (one required baseline Gateway lookup and, when configured, one dependent AWX lookup for Gateway-bound job IDs only), with no redirects; the AWX baseline lookup follows only validated same-origin job-list `next` pages preserving the exact `id__in` bound-job filter within the `MAX_JOB_PAGES` (`10`) / `MAX_JOB_RECORDS` (`50`) caps and the shared request budget, failing closed on unsafe or incomplete pagination. Supplemental AWX inspection is limited to at most 3 supplemental inspection tool launches (each launch is one allowlisted launch `POST`, bounded status polls up to `MAX_JOB_POLLS` and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`)), a 180-second hard deadline within the shared request budget, and 50 evidence records; failures are informational or partial, with no retries, cancellations or mutations.
- **Model output is not authoritative:** required baseline evidence and deterministic rules are independent of model behavior; explanation generation and the bounded graph summary may fail or be unconfigured, and model output never feeds the deterministic decision/failure-stage rules. Structured fallback states preserve deterministic fields; newly recognized failure patterns require an explicit deterministic rule update (trade-offs documented in ADR 0001/0002).
- **Request admission scope:** Authentication and rate/concurrency limits apply to `POST /v1/investigations` per process; `GET /healthz` stays open for probes. The API token is opt-in when unset for backward compatibility, so production deployments must configure `AFK_API_AUTH_TOKEN` and pair multi-worker/multi-replica limits with trusted ingress controls (see `docs/gateway-integration.md`). Admission does not alter investigation decisions or evidence.
- **Container/release scope:** automatic GitHub Releases/changelogs, source version bumps, deployment to a runtime environment, pre-release channels and additional investigator API features are out of scope. PR builds never publish; failed, malformed or off-main release tags publish nothing and never move `latest`.

## Documentation index

- [`GLOSSARY.md`](GLOSSARY.md) — domain language (AFK run, execution, execution binding, required baseline evidence, supplemental evidence, bounded graph investigation, investigation, evidence, structured summary, failure stage, decision category, recommended action).
- [`docs/adr/0001-deterministic-investigation-decisions.md`](docs/adr/0001-deterministic-investigation-decisions.md) — why decision categories stay deterministic and LangChain only explains.
- [`docs/contract.md`](docs/contract.md) — JSON contract 1.0/1.1, request/response/error documents, evidence and bindings, structured summary, deterministic rule table, failure-stage derivation and validator.
- [`docs/graph-investigation.md`](docs/graph-investigation.md) — architecture for deterministic required baseline collection, allowlisted supplemental read-only AWX inspections, implementation families, limits, AWX job-event normalization, sanitized input/redaction, versioned summary and tests.
- [`docs/gateway-integration.md`](docs/gateway-integration.md) — FastAPI endpoints, Gateway runtime configuration, read-only request, wire shape, response mapping and HTTP/source-state handling.
- [`docs/awx-integration.md`](docs/awx-integration.md) — AWX runtime configuration, required baseline read-only job lookup, read-only supplemental inspection boundary, status mapping, execution-binding proof and conflict/missing/ambiguous handling.
- [`docs/deadline-and-degradation.md`](docs/deadline-and-degradation.md) — shared request budget, concurrent sources, cancellation, timeout states, degradation/absence states and remaining-budget contract.
- [`docs/explanations.md`](docs/explanations.md) — LangChain providers, configuration, response shape, failure codes, fallback flow, explanation-only guard and tests.
- [`docs/provider-diagnosis.md`](docs/provider-diagnosis.md) — effective provider selection/precedence for both model paths, failure mapping, offline evidence status and safe read-only operator verification procedure.
- [`docs/provider-diagnostics.md`](docs/provider-diagnostics.md) — bounded structured runtime diagnostics for summary and explanation calls: logger name, event fields, failure categories, numeric HTTP status, tool-call count definitions, correlation semantics and redaction guarantees.
- [`docs/opencode-go-runbook.md`](docs/opencode-go-runbook.md) — operator runbook for OpenCode Go opt-in provider variables, canonical Go base URL, secure API-key handling, policy restrictions, gated live verification and blocked-verification notes.
- [`docs/container-builds.md`](docs/container-builds.md) — multi-stage image, shared reusable workflow, PR/main/release workflows, tag validation, immutability guard, digest-based `latest` promotion and local smoke checks.

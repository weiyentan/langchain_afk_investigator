# AFK Investigation JSON Contract 1.0 / 1.1

This document defines the machine-validated JSON contract and the
deterministic AWX-facing decision rules for a read-only investigation of one
AFK run. Issue #2 adds a FastAPI service and a read-only Gateway client over
this contract (`docs/gateway-integration.md`); issue #3 adds read-only AWX job
and execution evidence with proven execution bindings
(`docs/awx-integration.md`); issue #5 adds optional LangChain-generated
explanations with structured fallback states (`docs/explanations.md`);
issue #6 adds PR-only container builds and smoke checks
(`docs/container-builds.md`). Issue #13 adds the bounded LangGraph
investigation loop and the versioned structured summary response contract
(`docs/graph-investigation.md`); issues #19-#23 implement deterministic
required baseline evidence and the four allowlisted supplemental read-only AWX
inspection families, keeping the existing request entry point unchanged.
Issue #34 moves Gateway lookup to the canonical run and execution-bindings
contract, and issue #35 resolves bound AWX job IDs from those Gateway bindings
and verifies returned AWX job IDs and `extra_vars` before mapping AWX status as
execution evidence. Image publishing, remediation and state-changing actions
remain out of scope.

The request and error documents stay on `"schema_version": "1.0"`. Responses
use `"schema_version": "1.1"` and carry the required versioned `summary`
field; contract-1.0 response documents remain valid for backward
compatibility. The contract-1.0 response schema was extended in place with
additive, optional fields for issue #34: the `run_outcome` fact kind and the
optional Gateway execution-binding fields (`stage`, `outcome`,
`job_template_id`, `external_session_id`, `external_session_ids`,
`started_at`, `finished_at`, `failure_reason`, `failure_summary`). Existing
contract-1.0 response documents remain valid. The authoritative JSON Schemas
(Draft 2020-12) are:

- `src/afk_investigator/schemas/contract-1.0.schema.json`
- `src/afk_investigator/schemas/contract-1.1.schema.json` (response 1.1)

Both define three document kinds under `$defs`: `request`, `response`, and
`error` (the error/rejection document). Every object is strict
(`additionalProperties: false`). The validator dispatches responses by
`schema_version` and always validates requests and errors against 1.0.

## Request

Exactly one field, the AFK run identity:

```json
{"afk_run_id": "run-2026-001"}
```

`afk_run_id` is a non-empty, non-whitespace string (max 256 characters). It is
the only input; extra, missing, malformed or ambiguous input is rejected by the
schema.

## Response

Required top-level fields:

| Field | Meaning |
| --- | --- |
| `schema_version` | Constant `"1.1"` for API responses (contract-1.0 responses remain valid). |
| `afk_run_id` | The investigated AFK run; must match every evidence identity and execution binding. |
| `evidence` | Source-linked facts about the run or an execution (the service caps the response list at 50 items, retaining decision-critical baseline evidence first, distributing remaining slots across evidence sources when truncating, deduplicating identical repeated observations by freshness, keeping conflicting observations/duplicate IDs explicit, and filtering bindings/uncertainties that reference dropped IDs; critical overflow fails closed with explicit uncertainty). |
| `execution_bindings` | Recorded association between the run, an execution, and a job or session. |
| `failure_stage` | `{"status": "established"|"unknown", "value": "gateway"|"awx"|"afk_run"|"execution"|"none"|null, "evidence_ids": [...]}`. Unknown has `value: null`. |
| `decision` | Deterministic advisory classification: `category`, `recommended_action`, `advisory_only: true`, `authorizes_action: false`, `rule_id`, sorted `basis_evidence_ids`. |
| `source_states` | One state per queried source (`gateway`, `awx`). |
| `uncertainties` | Explicit facts that are not established, missing, conflicting or ambiguous. |
| `summary` | Required on contract-1.1 responses: versioned advisory structured summary with separate `findings`, `hypotheses` and `next_checks`. See below. |
| `explanation` | Optional slot in the schema; may be absent, `null`, or an explanation object with required `text` and optional `provider`, `model`, `status` (`ok`/`failed`/`unknown`) and structured `failure` (`code`, `detail`). API responses always include a structured explanation state (for example `unknown`/`not_configured` when no provider is configured). Never read by the rules; see `docs/explanations.md`. |
| `inspections` | Optional on contract-1.1 responses: array of sanitized supplemental inspection result envelopes, each with `status` (`ok`/`partial`/`unavailable`/`error`), `target`, `observed_at`, bounded source-linked `evidence` and `warnings`. Informational and backward-compatible; schema-optional and never an input to deterministic `decision` or `failure_stage` evaluation. |

### Structured summary (contract 1.1)

`summary` is a strict object with `version: "1"`, `status: "ok"|"unavailable"`,
and arrays `findings`, `hypotheses`, `next_checks` (each at most 20 items; each
`text` is non-empty and at most 2000 characters):

- `findings[]`: `{"text": "...", "evidence_ids": ["ev-..."]}`. Every finding
  must cite at least one evidence ID, and every cited ID must be present in the
  response's capped `evidence` list (enforced semantically by the validator).
- `hypotheses[]`: `{"text": "...", "confirmed": false}`. Hypotheses are always
  explicitly unconfirmed; `confirmed: true` is rejected by the schema.
- `next_checks[]`: `{"text": "..."}`. Advisory read-only checks only.
- `failure`: required when `status` is `"unavailable"`, forbidden when `"ok"`.
  Unavailable summaries carry empty arrays and a fixed-code, fixed-detail
  failure from the same sanitized code set as explanation failures
  (`not_configured`, `invalid_configuration`, `credential_rejected`,
  `rate_limited`, `provider_error`, `unavailable`, `timed_out`,
  `deadline_exceeded`, `empty_output`, `malformed_output`, `policy_violation`,
  `decision_mismatch`, `action_claim`, `tool_call_rejected`,
  `ungrounded_output`, `unexpected_error`). Details never contain credentials,
  raw source bodies or exception text.

Citation validation is referential only: it checks that finding citations
exist in the response's capped `evidence` list (the validator enforces this
semantically, and graph finalization re-checks it after cap handling, rejecting
unknown or dropped citations as `ungrounded_output`). It does **not** verify
that the cited evidence supports, entails or contradicts the finding's text,
hypotheses or next checks, and it does not fact-check model-generated
narrative. A model can therefore return a plausible but fabricated or
unsupported claim that cites a real evidence ID; such text may appear in an
`ok` advisory summary and must be treated as unverified.

The deterministic decision and failure-stage fields are computed from the
capped evidence and remain authoritative; they, along with the response
evidence, bindings, source states and uncertainties, are never derived from
summary text, so fabricated or unsupported summary claims cannot change them.
The summary is advisory and never authorizes an action.

### Evidence

Each evidence item includes `evidence_id`, `source` (`gateway` or `awx`),
`source_link` (URI), `identity` (`afk_run_id` and `execution_id`; `null` for
run-level facts), `observed_at` (RFC 3339 date-time), `fact_kind`,
`fact_state`, and `fact_value`.

- `fact_kind`: `run_status`, `run_outcome`, `execution_status`, `failure_stage`,
  `inspection_result`.
- `fact_state`: `established`, `unknown`, `not_established`, `conflicting`,
  `ambiguous`.
- Only `fact_state: "established"` may have a non-null `fact_value` (validated
  by the schema). Unsupported or non-established values cannot become a
  confirmed fact.
- `run_status` values: `succeeded`, `failed`, `running`, `pending`, `cancelled`.
  `run_status` remains supported for backward compatibility with older
  evidence.
- `run_outcome` values are the canonical Gateway run `outcome_status` values:
  `merged`, `closed`, `abandoned`, `open`. `merged` counts as successful,
  `open` as in progress, `abandoned` as a failed run outcome, and `closed` as a
  terminal non-success outcome that fails closed (no clean decision is
  inferred). A missing or null `outcome_status` is `not_established` and is
  never guessed.
- `execution_status` values: `succeeded`, `failed`, `running`, `pending`,
  `cancelled`, `timed_out`.
- `failure_stage` values: `gateway`, `awx`, `afk_run`, `execution`, `none`.
- `inspection_result` is informational supplemental inspection evidence added
  compatibly to contract 1.1. Its established `fact_value` is a bounded
  non-empty string (at most 512 characters); well-formed records are ignored by
  the deterministic rules for `decision` and `failure_stage`.
- Sanitized supplemental inspection result envelopes may be returned in the
  optional, backward-compatible contract-1.1 response `inspections` array.
  Each envelope has `status` (`ok`, `partial`, `unavailable` or `error`),
  `target`, `observed_at`, bounded source-linked `evidence` and `warnings`. The
  array is informational and schema-optional: responses omitting it remain
  valid, existing contract 1.0/1.1 compatibility is unchanged, and it does not
  change deterministic `decision` or `failure_stage` evaluation. Raw AWX
  payloads, credentials and exception text are never exposed.
- `execution_status` evidence requires a non-null `execution_id`; `run_status`
  and `run_outcome` require `execution_id: null`.

### Execution bindings

`execution_bindings[]` has `binding_id`, `afk_run_id`, `execution_id`,
`job_id`, `session_id`, `status` (`established`, `missing`, `unknown`,
`conflicting`, `ambiguous`), `source`, `source_link`, and `evidence_ids`.
An established binding requires at least one of `job_id`/`session_id`, a URI
source link and at least one evidence reference. Non-established bindings must
leave `job_id`, `session_id` and `source_link` null so no binding is guessed.

Gateway bindings also carry optional `stage` (`develop_loop`, `mr_reviewer`,
`mr_developer`), mapped `outcome` (`succeeded`, `failed`, `running`,
`cancelled`), `job_template_id`, `external_session_id`, `external_session_ids`,
RFC 3339 `started_at`/`finished_at`, and `failure_reason`/`failure_summary`.
Gateway execution outcomes map deterministically: `completed -> succeeded`,
`failed -> failed`, `cancelled -> cancelled`, `running -> running`; the binding
`outcome`, its `execution_status` evidence and these mapped fields come from the
same canonical binding record. For Gateway bindings the canonical `binding_id`
is used as `execution_id` (Gateway v1 bindings do not expose a separate
`execution_id`), `job_id` is mapped from `awx_job.job_id` (legacy top-level
`job_id` only when nested is absent), and `session_id` is the primary
`external_session_id` (or explicit legacy binding-level `session_id`, then the
first `external_session_ids` entry when no singular id is supplied). A
non-canonical persisted `stage` string maps to `null` rather than guessing or
rejecting the entire bindings response.

AWX baseline evidence is verified against those Gateway bindings rather than
querying AWX by run identifier: bound AWX job IDs come only from Gateway
`data[].awx_job.job_id`, AWX jobs are fetched with a bounded
`GET /api/v2/jobs/?id__in=<comma-separated bound job IDs>` call (never
`afk_run_id`, `extra_vars__*` or `search` filters), the returned job `id` must
match a bound `job_id`, and `json.loads(job["extra_vars"])["afk_run_id"]` must
equal the requested `afk_run_id`. AWX `status` values map to
`execution_status` (`successful -> succeeded`, `failed`/`error -> failed`,
`canceled`/`cancelled -> cancelled`, `running -> running`,
`pending`/`waiting`/`new -> pending`, `timed_out -> timed_out`), and AWX
evidence uses the Gateway binding's `binding_id` as its `execution_id` and
Gateway session IDs for session binding. Watcher jobs that only carry
`afk_run_id` in `extra_vars` are not Gateway execution bindings and are never
mapped as execution evidence or bindings.

### Three distinct absence/failure states

The contract keeps these separate:

1. **Source answered with no match**: `source_states[].status` is
   `answered_no_match` (the source was reached and returned no matching
   evidence).
2. **Source unavailable/failed/timed out**: `source_states[].status` is
   `unavailable`, `failed`, or `timed_out`.
3. **Fact exists but is unknown or not established**: an evidence item has
   `fact_state` `unknown`/`not_established`/`conflicting`/`ambiguous` with
   `fact_value: null`, or an `uncertainties[]` entry records the topic and
   state (`unknown`, `not_established`, `missing`, `conflicting`,
   `ambiguous`).

Missing, conflicting, ambiguous or non-established evidence is never rendered
as a confirmed fact. Conflicting facts for the same subject and fact kind,
conflicting bindings, conflicting source states and conflict/ambiguity markers
all fail closed. The validator also recomputes `decision` and `failure_stage`
from the response evidence; a response that claims a confirmed/healthy outcome
over conflicting evidence is rejected.

### Decision

`decision` is a stable advisory classification, not an instruction to mutate
AFK or AWX:

- `no_failure_detected` → `no_action`
- `failure_detected` → `inspect_failure`
- `execution_timed_out` → `inspect_timeout`
- `execution_in_progress` → `monitor_execution`
- `insufficient_evidence` → `collect_missing_evidence`
- `conflicting_evidence` → `manual_review`
- `unknown` → `manual_review`

`advisory_only` is always `true` and `authorizes_action` is always `false`
(constrained by the schema and produced by every rule).

### Error / rejection

```json
{
  "schema_version": "1.0",
  "error": {
    "code": "invalid_request",
    "kind": "rejection",
    "message": "Request must contain only a non-empty afk_run_id string.",
    "details": [{"field": "afk_run_id", "issue": "required"}]
  }
}
```

`code` is `invalid_request`, `unsupported_schema_version`, `not_found`, or
`internal_error`; `kind` is `rejection` or `error`; optional `afk_run_id` and
`details[]` (`field`, `issue`) are allowed. Extra fields such as raw stack
traces are rejected.

## Deterministic rule table

Rules live in `src/afk_investigator/rules.py` and are pure Python: no network,
model, filesystem, clock, random or write access. They inspect evidence,
bindings, source states and uncertainties only; `summary` and `explanation`
are never inputs.
Tables are evaluated in priority order and the first matching rule wins:

| Priority | `rule_id` | Condition | `category` | `recommended_action` |
| --- | --- | --- | --- | --- |
| 1 | `conflict.fail_closed` | Conflicting values for the same subject/kind, conflicting failure stages, conflicting/ambiguous bindings, source states or uncertainty markers. | `conflicting_evidence` | `manual_review` |
| 2 | `unsupported.fail_closed` | Malformed or unsupported evidence/binding/uncertainty/source-state values. | `unknown` | `manual_review` |
| 3 | `failure.detected` | Established failed execution, failed/abandoned run outcome, failed run status or non-none failure stage. A failed execution remains failed even if another execution recovers the run. | `failure_detected` | `inspect_failure` |
| 4 | `execution.timed_out` | Established timed-out execution. | `execution_timed_out` | `inspect_timeout` |
| 5 | `source.unavailable` | Any source `unavailable`, `failed` or `timed_out`. | `insufficient_evidence` | `collect_missing_evidence` |
| 6 | `evidence.unresolved` | Evidence is `unknown`/`not_established`, or an uncertainty is `unknown`/`not_established`/`missing`, or a binding is `missing`/`unknown`. | `unknown` | `manual_review` |
| 7 | `source.no_match` | Any source answered `answered_no_match`. | `insufficient_evidence` | `collect_missing_evidence` |
| 8 | `execution.in_progress` | Established `running`/`pending` execution or run, `open` run outcome, all queried sources `answered_with_match`, and no higher-priority condition. | `execution_in_progress` | `monitor_execution` |
| 9 | `no_failure.clean` | All queried sources `answered_with_match`, no unresolved/conflicting/unsupported evidence, and all established status values are `succeeded` or `merged`. | `no_failure_detected` | `no_action` |
| 10 | `unknown.fail_closed` | Fallback for unsupported/insufficient combinations (including empty evidence). | `unknown` | `manual_review` |

`basis_evidence_ids` is always sorted and de-duplicated, so rule output is
independent of input list order. Repeating evaluation with the same evidence
always yields the same decision and failure stage.

### Failure stage derivation

- Conflicting/unsupported/unknown conditions → `{"status": "unknown", "value": null, "evidence_ids": []}`.
- Established explicit non-none `failure_stage` evidence → that value.
- Established failed or timed-out execution → `execution`.
- Established failed or abandoned run outcome/status without execution failure → `afk_run`.
- All-status-succeeded/merged clean investigation → `none`.
- Otherwise (e.g. running/in-progress or insufficient evidence) → `unknown`.

## ADR 0001 / 0002 boundary

Per `docs/adr/0001-deterministic-investigation-decisions.md` and
`docs/adr/0002-bounded-read-only-langgraph-evidence.md`, deterministic rules,
not LangChain, LangGraph or any other model output, select
`decision.category`, `decision.recommended_action` and `failure_stage`.
Required baseline Gateway and configured AWX evidence is collected
deterministically before model-directed work, so model availability, failure,
timeout or tool choice cannot change those fields. The bounded graph may only
request allowlisted, narrowly scoped, read-only supplemental AWX job templates
within at most 3 supplemental inspection tool launches (each launch is one
allowlisted launch `POST`, bounded status `GET` polls up to `MAX_JOB_POLLS` and
one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`)), a 180-second hard deadline and 50 evidence records,
and draft the advisory `summary`; AWX job-event JSON is normalized into existing
evidence contracts, and failures are informational or partial. The `explanation`
slot is optional in the schema (may be absent, null, or a
success/failure/unknown explanation object; service responses always include a
structured state). Neither `summary` nor `explanation` is an input to rule
evaluation or semantic decision validation. Model output can neither change
deterministic fields nor authorize an AFK/AWX/Kubernetes mutation, remediation
or recovery; the schema pins `advisory_only: true` and `authorizes_action: false`,
and validation recomputes the deterministic fields from evidence regardless of
any supplied summary or explanation. The existing `POST /v1/investigations`
entry point and request remain unchanged. Structured summary/explanation
failures (`status` `failed`/`unknown` or unavailable with
`failure.code`/`failure.detail`, no raw secrets or upstream bodies) are
validated by the schema; `docs/graph-investigation.md` and
`docs/explanations.md` document the component-specific configuration and
fallback states.

## Validation entry point

Reusable Python API (`src/afk_investigator/validate.py`):

- `validate_document(document, kind=None)` — returns the detected/validated
  kind (`request`, `response`, `error`) or raises `ContractValidationError`.
- `validation_errors(document, kind=None)` — returns a list of violation
  strings (empty means valid).

CLI:

```bash
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid/*.json
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/invalid/*.json
# Directory arguments are supported; process exits nonzero on any invalid file.
PYTHONPATH=src python3 -m afk_investigator.validate fixtures/valid
```

After `pip install -e .`, `python -m afk_investigator.validate` and the
`afk-investigator-validate` console script work without `PYTHONPATH`.

Validation runs JSON Schema validation (including formats) and, for responses,
semantic checks: run identity consistency, unique evidence/binding IDs, valid
evidence references, one state per source, deterministic equality of
`decision` and `failure_stage`, and for contract 1.1 that every
`summary.findings[].evidence_ids` cites an evidence ID present in the response
and every hypothesis is unconfirmed. For summaries this citation check is
referential only: it confirms cited evidence IDs exist, not that the cited
evidence supports the claim, and summary text is advisory and not fact-checked.
Responses are dispatched to the 1.0 or 1.1 schema by `schema_version`;
unsupported versions are rejected.

## Fixtures and tests

- `fixtures/valid/` — request, error and one response fixture for every
  supported decision category/action, plus source-failure, no-match,
  not-established, conflicting, empty, explanation-present, structured
  explanation-failure and contract-1.1 summary responses.
- `fixtures/invalid/` — extra-property, non-advisory decision, unknown source
  state, mismatched run identity, missing error code, a conflicting evidence
  response falsely claiming `no_failure_detected`, and contract-1.1 summaries
  with unknown citations or a confirmed hypothesis.
- `scripts/generate_fixtures.py` — deterministic fixture generator. Response
  fixtures use the canonical `run_outcome` fact kind; legacy `run_status`
  acceptance remains covered by a dedicated backward-compatibility test.
- `tests/test_contract.py` — covers every category/action, unknown and
  insufficient paths, conflicts/ambiguity/unsupported input, source-failure
  distinctions, failure-stage derivation, order-independent repeatability,
  explanation isolation, invalid fixture rejection and CLI exit behavior.
- `tests/test_graph.py` — offline API-level LangGraph tests with a scripted
  model and fake Gateway/AWX tools covering deterministic required baseline
  evidence, verdict invariance, allowlisted supplemental AWX normalization, the
  limits of 3 supplemental inspection tool launches, 180 seconds and 50
  evidence records, citations (including fabricated advisory claims that
  cannot change deterministic fields and unknown-citation rejection),
  partial/error statuses, redaction and model failure.

Run tests from the repository worktree root:

```bash
python3 -m pytest -q
```

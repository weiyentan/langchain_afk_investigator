# Bounded LangGraph Investigation

Issue #13 adds a bounded, read-only LangGraph model/tool loop to
`POST /v1/investigations` without changing the endpoint or the
`{"afk_run_id": "..."}` request shape. The deterministic rule table remains
authoritative for `decision` and `failure_stage` (ADR 0001/0002); the model
only selects narrowly scoped read-only evidence tools and drafts the advisory
structured summary.

## Graph and per-request state

`src/afk_investigator/graph.py` defines a LangGraph `StateGraph` with four
nodes:

1. `gather_gateway` — always queries the configured Gateway first (required
   Gateway evidence) using the existing read-only `GatewayClient` mapping.
2. `model_decide` — sends the model only a sanitized evidence projection and
   chooses either a read-only tool call or a final structured summary.
3. `run_tools` — executes only the `fetch_awx_jobs` read-only tool through the
   configured `AwxClient` (single GET, no redirects, no mutations), bounded by
   the shared deadline.
4. `finalize` — bounds evidence/references and marks the summary unavailable
   on model failure, falling back to the deterministic investigation.

The graph is compiled per request with fresh in-memory state and **no
checkpointer**, persistence or cross-request state. Existing deterministic
investigations without a configured investigation model continue to gather
Gateway/AWX concurrently and return the deterministic response with a
structured `not_configured` unavailable summary.

## Model and tool limits

| Limit | Value |
| --- | --- |
| Model tool calls | At most 3 per investigation (`MAX_TOOL_CALLS`). Further tool calls are rejected and produce an unavailable summary (`tool_call_rejected`). |
| Response evidence list | At most 50 items (`MAX_EVIDENCE_ITEMS`); when over the cap, unique items keep round-robin slots across sources (so AWX evidence is not dropped merely because Gateway was gathered first) and are emitted in original order; bindings/uncertainties referencing dropped IDs are filtered. |
| Structured summary | At most 20 findings, 20 hypotheses and 20 next checks; each `text` is non-empty and at most 2000 characters. |
| Hard deadline | Configurable graph cap, default 180 seconds (`AFK_GRAPH_DEADLINE_SECONDS`, `graph_deadline_seconds=`); the effective deadline is the smaller of the remaining shared request budget and the graph cap, and the loop can finish earlier. |

The only model tool is `fetch_awx_jobs`: a read-only AWX jobs lookup for the
requested `afk_run_id`. It is exposed only when AWX is configured; tool
arguments are restricted to an optional matching `afk_run_id`, unknown or
excessive calls are rejected, and no AFK/AWX/Kubernetes mutation, deployment,
recovery, launch or restart exists.

## Sanitized model input and redaction

The model receives a strict allowlisted payload containing `afk_run_id`,
contract evidence (including `source_link`), execution bindings, source
states, uncertainties, tool usage and available tool metadata. It never
receives credentials, bearer headers, raw upstream bodies or exception text.
Source-state details are the existing fixed sanitized strings. Logs contain
only fixed failure codes/messages; provider transport logs are suppressed.
Summary output containing configured Gateway/AWX tokens, the investigation-model
provider API key, `Traceback`/`Authorization: Bearer`, action claims, malformed
structures or citations to unknown evidence IDs is rejected and the summary is
marked unavailable.

## Versioned structured summary

Contract-1.1 responses include a required `summary` validated against
`src/afk_investigator/schemas/contract-1.1.schema.json`:

```json
{
  "version": "1",
  "status": "ok",
  "findings": [
    {"text": "The AWX job for execution exec-1 failed.", "evidence_ids": ["ev-awx-job-101"]}
  ],
  "hypotheses": [
    {"text": "The failure may be related to an upstream error.", "confirmed": false}
  ],
  "next_checks": [
    {"text": "Inspect the linked AWX job and Gateway run source links."}
  ]
}
```

- `findings` cite evidence IDs present in the capped response evidence list;
  semantic validation rejects unknown citations.
- `hypotheses` are always explicitly `confirmed: false`.
- `next_checks` are advisory read-only checks.
- On model generation failure (including timeout, malformed/ungrounded output,
  tool limit or configuration failure) the deterministic investigation is
  returned unchanged with:
  `{"version": "1", "status": "unavailable", "findings": [], "hypotheses": [], "next_checks": [], "failure": {"code": "...", "detail": "..."}}`.
  When AWX is configured but was not already fetched, the fallback gathers AWX
  deterministically within the remaining budget (or records a structured
  `timed_out` AWX state if no budget remains) so the deterministic decision and
  failure stage match the normal deterministic investigation.

## Configuration and injection

- `create_app(..., investigation_model=...)` injects a scripted/offline model
  (any object with async/sync `ainvoke(payload)`, `invoke(payload)` or callable),
  and `create_app(..., graph_deadline_seconds=...)` overrides the graph cap.
  Existing `client=`/`awx_client=` seams inject fake tools for offline API tests.
- Runtime provider configuration uses `AFK_INVESTIGATION_PROVIDER` (`openai`,
  `opencode_go`, `openrouter`, `none`, normalized like the explanation
  provider) and `AFK_INVESTIGATION_MODEL`, reusing the existing `OPENAI_*`,
  `OPENCODE_GO_*` and `OPENROUTER_*` base URL/API key variables and provider
  normalization/fallback mapping from `explanations.py`. Provider URLs/keys are
  never returned or logged.
- If neither `AFK_INVESTIGATION_PROVIDER` nor `AFK_INVESTIGATION_MODEL` is
  present (and no model is injected), no investigation model is built and the
  response summary is `unavailable` with `not_configured`. If either variable
  is present, the graph loop runs with fail-closed summary fallback: an explicit
  `none` (or an unset provider with `AFK_INVESTIGATION_MODEL` set) yields
  `not_configured`, while an unrecognized provider or missing/invalid model,
  base URL or API key yields `invalid_configuration`. Deterministic evidence
  and decision/failure-stage fields are still returned in every case.
- Existing explanation configuration (`AFK_EXPLANATION_*`) remains independent
  so optional explanation generation guardrails are unchanged.

## Tests

`tests/test_graph.py` is an offline API-level suite using a scripted model and
fake Gateway/AWX tools. It covers required Gateway routing, model-selected AWX
tool use, the 3-tool-call limit, the 50-evidence cap, configurable graph
deadline/early completion, citation and unconfirmed-hypothesis validation,
credential/raw-body/exception redaction, and deterministic fallback on model
failure. `fixtures/valid/response_summary_1_1.json`,
`fixtures/valid/response_summary_unavailable_1_1.json` and
`fixtures/invalid/response_summary_*.json` cover contract validation.

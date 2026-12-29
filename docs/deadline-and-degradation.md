# Shared Deadline and Degraded-Source Responses

Issue #4 makes a one-run investigation honest and bounded when a source is
slow, broken or empty. The service creates **one** shared monotonic deadline
when the request is accepted and uses it for the complete Gateway + AWX
investigation, including required baseline collection and, when an
investigation model is configured, the bounded LangGraph supplemental
inspection loop. A source or model/tool step never receives a fresh deadline
of its own. The bounded LangGraph investigation implements required baseline
evidence and allowlisted supplemental AWX inspections described below and in
`docs/graph-investigation.md`.

## Deadline configuration

| Setting | Meaning |
| --- | --- |
| `AFK_INVESTIGATION_DEADLINE_SECONDS` | Positive finite whole-request budget in seconds. Defaults to `60`. Invalid, non-finite, zero or negative values fall back to the default. |
| `AFK_GRAPH_DEADLINE_SECONDS` | Positive finite hard cap for the bounded LangGraph investigation/model loop in seconds. Defaults to `180`. The effective graph deadline is always `min(remaining shared request budget, remaining graph hard cap)`, so a request can finish earlier. Invalid, non-finite, zero or negative values fall back to `180`. |

`create_app(...)` accepts `deadline_seconds=`, `graph_deadline_seconds=`,
`monotonic_clock=`, `budget_factory=` and `investigation_model=` for
deterministic tests. `GatewayConfig`/`AwxConfig` keep their per-source timeout
settings; the effective request timeout is always
`min(configured_source_timeout, remaining_shared_budget)`. The graph hard
deadline uses the same monotonic budget clock and never resets it.

## One budget from acceptance to response

`afk_investigator.budget.RequestBudget` records the start time from an
injectable monotonic clock and exposes:

- `remaining_seconds()` — remaining time, clamped at `0.0`;
- `now()` — current reading from the shared monotonic clock;
- `expired()` — whether the deadline has passed;
- `timeout_for(cap_seconds)` / `resolve_timeout(...)` — remaining budget
  optionally capped by a per-source timeout;
- `deadline_seconds`, `started_at`, `deadline`, `elapsed_seconds()`.

`POST /v1/investigations` creates the budget at request entry. The same budget
object is passed to the service, then to the source clients (and to the bounded
graph/model/tool loop when configured). `InvestigationService`
accepts an optional `budget=` in `investigate()`, `investigate_async()`,
`investigate_with_context()`, `investigate_run()` and
`investigate_run_async()`; when omitted it creates one with the configured
deadline. Reusing or passing a budget never resets the deadline.

## Concurrent sources, cancellation and timeout states

Required baseline Gateway and configured AWX evidence is gathered
deterministically before model-directed work, whether or not an investigation
model is configured. Gateway and AWX baseline lookups run as bounded
`asyncio` tasks while the service waits with
`asyncio.wait(..., timeout=budget.remaining_seconds())`, and each client
derives its `httpx` timeout and `asyncio.wait_for` bound from the same
remaining budget. Baseline AWX pagination re-resolves the remaining-budget
timeout before every page request; an expired budget before or between pages
stops pagination and reports `timed_out` without partial page evidence. When an
investigation model is configured, each supplemental
inspection tool launch is bounded by
`asyncio.wait_for(..., timeout=remaining)` using the smaller of the shared
budget and the 180-second graph hard cap. When the shared deadline expires:

- pending tasks are cancelled and awaited cleanly;
- any source or model/tool step that did not finish becomes a structured
  `timed_out` source state or unavailable summary (`detail` is a fixed generic
  message, never exception text or a secret);
- the service still constructs, validates and returns a contract-1.1 response.

Synchronous injected clients and models are run in daemon threads so a hanging
test client or model can be abandoned at the deadline without blocking response
delivery or process shutdown. Upstream response bodies are read as bounded
streams within the same per-request timeout and `asyncio.wait_for` bound, so
a slow or oversized upstream body cannot extend the shared deadline. No
retries are issued and redirects are not followed, so neither can extend the
budget; baseline AWX pagination only follows validated same-origin job-list
next pages within the documented page/record caps (`MAX_JOB_PAGES` `10`,
`MAX_JOB_RECORDS` `50`) and the same shared deadline. An already-expired
budget skips new source requests and reports
those sources as `timed_out` (and the graph marks its summary unavailable with
`deadline_exceeded`).

## Degradation and absence states

The contract keeps three distinct situations separate:

1. **Source answered with no matching evidence** — `source_states[].status`
   is `answered_no_match`.
2. **Source unavailable, failed or timed out** — `source_states[].status` is
   `unavailable`, `failed` or `timed_out`. Credential rejection, 5xx, transport
   failure, malformed payloads and deadline timeouts all stay structured and
   redacted.
3. **Evidence exists but does not establish a fact/stage/category** — evidence
   uses non-established `fact_state` values and/or `uncertainties[]` records
   the topic (`evidence`, `failure_stage`, `decision_category`, ...) and state.

Partial and broken-source responses retain usable evidence from any source
that succeeded. For each failed/timed-out/unavailable source the service adds
an `evidence` uncertainty with state `not_established`; when the deterministic
result leaves `failure_stage` unestablished or the decision category at
`unknown`/`insufficient_evidence`, it also records `failure_stage` and
`decision_category` uncertainties with state `unknown`. Details are fixed
strings and never include response bodies, exceptions, stack traces or
credentials. Both sources failing yields a contract-valid response with both
structured failures, empty/factual evidence only and the deterministic
`insufficient_evidence` / `collect_missing_evidence` decision (never a
fabricated failure category, and `authorizes_action` remains `false`).

## Remaining budget contract for later optional steps

Service callers that need to run a later optional step (for example the
explanation slice) use `investigate_with_context()` /
`investigate_run_with_context()`, which return an `InvestigationContext`:

- `context.response` — the validated contract response dict;
- `context.budget` — the same `RequestBudget` instance;
- `context.remaining_seconds()` / `context.remaining_budget_seconds`.

A later step must be bounded by `ctx.remaining_seconds()` (or
`ctx.budget.timeout_for(...)`) and must not create a new budget or add its own
timer past the original deadline. Deterministic evidence and decision fields
are already complete before any later optional step such as explanation
generation runs.

Issue #5's LangChain explanation step uses this contract: it runs only after
the deterministic response has been computed and validated, receives the same
`RequestBudget` through `remaining_seconds()`, never retries and is cancelled
at the shared deadline. When no provider/model configuration is supplied, no
model call is made and the response carries a structured explanation state with
status `unknown` and failure code `not_configured`. If no budget remains, the
model is not called and the response carries a structured
`unknown`/`deadline_exceeded` explanation state; slow Gateway/AWX plus a slow
model cannot extend the total. See `docs/explanations.md`.

## Bounded LangGraph investigation limits

The bounded LangGraph investigation runs required baseline Gateway and
configured AWX job collection deterministically under the same shared budget,
before any model-directed work. When an investigation model is configured or
injected, a per-request in-memory LangGraph loop may then request only
allowlisted, narrowly scoped, read-only supplemental AWX job templates, within
the shared budget and the configurable 180-second default graph hard cap:

- Required baseline collection cannot be skipped by model choice, failure,
  unavailability or timeout; missing, unavailable, timed-out or no-match
  baseline sources remain explicit source states and uncertainties, and a
  failed execution remains failed even if a later execution recovers.
- At most 3 supplemental inspection tool launches are executed across the four
  allowlisted inspection families (OpenCode activity template #219, OpenCode
  runner #303, FastAPI Gateway read-only template #501, and Kubernetes #500);
  each launch is one allowlisted launch `POST`, bounded status `GET` polls up to
  `MAX_JOB_POLLS` (`600`) and one bounded job-events read (first page plus validated same-origin `next` pages up to `MAX_JOB_EVENT_PAGES`/`MAX_JOB_EVENT_RECORDS`), and requests beyond the
  limit are rejected.
- The response `evidence` list is capped at 50 records. Decision-critical
  baseline evidence is preserved or the result reports explicit uncertainty
  rather than silently dropping it; unique evidence is selected
  deterministically and bindings/uncertainties referencing omitted evidence
  remain honest. Individual inspection outputs are also capped (for example 50
  activity records or redacted pod-log lines).
- Supplemental inspection tool launches are bounded by the smaller of the
  remaining shared budget and the 180-second graph hard cap; slow sync calls
  run in daemon threads and are abandoned at the deadline. The loop can finish
  earlier whenever the model returns a summary or a model/tool failure is
  known.
- Missing templates, malformed or unavailable AWX event data, timeouts and
  tool failures are informational or partial results with sanitized warnings;
  AWX job-event JSON is normalized into existing evidence contracts. Such
  failures do not alter deterministic baseline decisions or produce a clean
  verdict from missing required evidence.
- A model timeout, provider/config error, malformed/ungrounded summary or
  deadline exhaustion returns the deterministic baseline investigation and
  marks `summary.status: "unavailable"` with a fixed sanitized failure;
  deterministic decisions and failure stages are computed only by `rules.py`.
- No checkpointer, persistence or cross-request graph state is used. No
  remediation, mutation or recovery is permitted. See
  `docs/graph-investigation.md`.

## Tests

`tests/test_deadline.py` uses local stub HTTP servers and fixtures only (no
live credentials) to cover: budget defaults/env parsing, injected monotonic
clock, Gateway failure with AWX success, AWX failure with Gateway success,
Gateway/AWX delay past the deadline, both sources slow sharing one deadline,
both failing, credential rejection and empty responses, contract validation,
uncertainty states, secret/stack-trace redaction and remaining-budget exposure.
`tests/test_graph.py` covers the bounded graph hard deadline (including
configurable caps and early completion), required baseline collection, verdict
invariance, supplemental AWX job-event normalization, tool/evidence limits,
sanitized redaction, partial/error statuses and deterministic fallback without
live calls, as specified in `docs/graph-investigation.md`. Existing issue
#1-#3 tests remain green.

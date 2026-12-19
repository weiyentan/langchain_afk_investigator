# AFK Run Investigation

Language for describing evidence and findings about an AFK platform run.

## Language

**AFK run**:
One durable engineering outcome identified by an `afk_run_id`. A run may contain more than one **execution**.

**Execution**:
One attempt or phase of work within an **AFK run**. A failed execution remains failed even if recovery adds another execution.

**Execution binding**:
The recorded association between an **AFK run**, an **execution**, and the job or session that performed it.

**Investigation**:
A read-only assessment of one **AFK run** using available **evidence**.

**Required baseline evidence**:
The Gateway **evidence** and configured AWX job **evidence** gathered deterministically before model-directed work. Deterministic rules compute the official **decision category** and **failure stage** from this baseline regardless of model selection, availability or failure.

**Supplemental evidence**:
Optional source-linked **evidence** gathered through allowlisted, read-only AWX inspections within fixed call, record and deadline limits. Missing, partial, unavailable or failed supplemental evidence is explicit and informational, and supplemental findings stay advisory unless a separately defined deterministic rule and evidence acquisition policy makes them authoritative.

**Bounded graph investigation**:
A per-request, in-memory LangGraph loop that runs after required baseline **evidence** is collected, may request allowlisted read-only supplemental AWX inspections within fixed call, record and deadline limits, and drafts a **structured summary**. It keeps no cross-request state and never authorizes an action.

**Structured summary**:
The advisory, versioned part of an **Investigation** response that separates findings (each citing evidence IDs present in the response), explicitly unconfirmed hypotheses, and read-only next checks. Citation validation is referential only: cited evidence IDs must exist in the response, but claim-evidence support and factual accuracy are not verified. It never determines the **decision category** or **failure stage**.

**Evidence**:
A source-linked fact about an **AFK run** or **execution**, including its identity and time.

**Failure stage**:
The part of an **AFK run** where an **investigation** locates a problem. It may be unknown when the **evidence** does not establish one.

**Decision category**:
A stable classification of an **investigation** that an AFK workflow can use in its own decision rules. It is advisory and does not authorize an action.

**Recommended action**:
A stable advisory next-step classification supported by an **investigation**. The receiving workflow or operator decides whether to act.

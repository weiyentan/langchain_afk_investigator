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

**Evidence**:
A source-linked fact about an **AFK run** or **execution**, including its identity and time.

**Failure stage**:
The part of an **AFK run** where an **investigation** locates a problem. It may be unknown when the **evidence** does not establish one.

**Decision category**:
A stable classification of an **investigation** that an AFK workflow can use in its own decision rules. It is advisory and does not authorize an action.

**Recommended action**:
A stable advisory next-step classification supported by an **investigation**. The receiving workflow or operator decides whether to act.

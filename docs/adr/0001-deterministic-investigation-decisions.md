# Keep AFK decision categories deterministic

The investigator gathers read-only evidence and assigns AWX-facing decision categories with deterministic rules. LangChain explains the evidence and uncertainty but does not select categories or change AFK state. This keeps AWX decisions stable when model wording or availability changes; the trade-off is that newly recognized failure patterns require an explicit rule update.

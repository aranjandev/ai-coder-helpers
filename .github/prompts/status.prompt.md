---
description: "Report the current status of a workflow without executing anything."
agent: "orchestrator"
argument-hint: "JIRA ticket key (e.g., PROJ-123)"
---

# /status

Run `jira2pr status <TICKET-KEY>` and summarize `workflow`, `current_state`, `status`, retry counts, escalations and history. Do not run any step or modify state.

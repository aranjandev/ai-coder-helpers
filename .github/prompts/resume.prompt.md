---
description: "Resume an in-progress workflow from its persisted state file."
agent: "orchestrator"
argument-hint: "JIRA ticket key (e.g., PROJ-123)"
---

# /resume

Resume the ticket's workflow. In Delegate mode run `jira2pr resume <TICKET-KEY>`. If the user asked for Steps mode, continue the `jira2pr next` / `jira2pr record` loop. Supported workflows: `feature`.

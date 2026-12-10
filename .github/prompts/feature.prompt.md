---
description: "Run the feature workflow headless from a JIRA ticket."
agent: "orchestrator"
argument-hint: "JIRA ticket key (e.g., PROJ-123) or URL"
---

# /feature

Run the `feature` workflow for the given ticket in **Delegate** mode:

```bash
jira2pr run feature <TICKET-KEY>
```

Report the final status and history it prints.

## States

| State | Worker | Judged by | Max Attempts |
|-------|--------|-----------|--------------|
| `preflight` | — (deterministic) | test command on the unmodified repository | 1 |
| `jira-ingest` | `jira-reader` | validator + supervisor (`jira-ingest`) | 2 |
| `plan` | `planner` | validator + supervisor (`planning`) | 3 |
| `implement` | `coder` | deterministic checks | 4 |
| `run-tests` | — (deterministic) | `jira2pr verify-implementation` | shared `implement-cycle` (5) |
| `review` | `reviewer` | `review-verdict` block | shared `implement-cycle` (5) |
| `submit` | `pr-author` | deterministic checks | 1 |
| `done` | — | terminal (outcome: success) | — |
| `human-review` | — | terminal (outcome: escalated) | — |

Workflow definition: `.jira2pr/workflows/feature.workflow.yaml`. State: `.jira2pr/state/<TICKET-KEY>.yaml`. The jira2pr executor owns every transition, retry and validation; never decide them yourself.

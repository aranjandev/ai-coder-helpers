---
description: "Run the feature workflow step by step with visible sub-agents."
agent: "orchestrator"
argument-hint: "JIRA ticket key (e.g., PROJ-123) or URL"
---

# /feature-steps

Run the `feature` workflow for the given ticket in **Steps** mode:

1. `jira2pr next <TICKET-KEY> --workflow feature` prints the next step as JSON.
2. Invoke the named sub-agent with `message` verbatim (for `evaluate`, save the
   supervisor's reply to `decision_file`).
3. `jira2pr record <TICKET-KEY>` validates and records the step.

Repeat until the action is `done`, then report the final status.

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

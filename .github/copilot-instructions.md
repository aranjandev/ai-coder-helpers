# Project Instructions

<!-- CUSTOMIZE: Replace with a brief description of your project — what it does, who uses it, and its primary purpose. -->
## Overview

...

<!-- CUSTOMIZE: Replace with your project's language stack, formatting and linting tools, and any style rules agents should follow when generating or editing code. -->
## Code Style

- Languages: ...
- Formatter: ...
- Key conventions: ...

<!-- CUSTOMIZE: Describe your project's architecture — type of project, key directories, major modules, and how they relate. -->
## Architecture

- Project type: ...
- Key directories:
  - `src/` — ...
  - `tests/` — ...

<!-- CUSTOMIZE: Describe how to build, run, and test the project. Include the commands agents should use to verify their changes compile and tests pass. -->
## Build and Test

```bash
# Install dependencies
...

# Run tests
...

# Build
...
```

<!-- CUSTOMIZE: List any project-specific conventions agents must follow — naming patterns, file organisation rules, patterns to avoid, etc. -->
## Conventions

- ...

<!-- CUSTOMIZE: List runtime and development dependencies, including any CLIs or external services agents will need access to. -->
## Dependencies

- ...

<!-- CUSTOMIZE: Document required environment variables and any external tool authentication agents need (e.g. API tokens, CLI logins). -->
## Environment

- `ENV_VAR_NAME` — Description of what it's for
- GitHub CLI (`gh`) must be authenticated via `gh auth login`
- JIRA credentials:
  - `JIRA_API_TOKEN` — Personal access token for JIRA REST API
  - `JIRA_BASE_URL` — Base URL of your JIRA instance (e.g., `https://yourcompany.atlassian.net`)
<!-- AGENTS_SECTION:AUTO_GENERATED -->

## How Agents Contribute to Code

> This section is managed by jira2pr. Do not remove or modify it. Agents rely on it to understand available agents and workflows.

Agents in this project execute **workflows**, deterministic state machines defined in `.jira2pr/workflows/*.workflow.yaml` (for example, `feature`). Each state defines its worker, consumed and produced artifacts, success criteria, retry policy, and transitions.

The jira2pr executor owns every workflow: transitions, retry budgets, artifact validation, implementation checks, git and pull-request actions, and state. It runs in one of two ways:

1. **Headless** (`jira2pr run <workflow> <TICKET-KEY>`): the executor runs each role itself through the agent CLI configured in `.jira2pr/config/execution.yaml` (Copilot CLI or Claude Code, with any local or remote model per role).
2. **Step protocol** (IDE agent sessions): the **orchestrator** agent runs `jira2pr next <TICKET-KEY>`, invokes the sub-agent it names with the given message, then runs `jira2pr record <TICKET-KEY>`. The executor validates and records each step.

Deterministic checks run before any LLM judgment: `jira2pr validate-artifact` for artifacts and `jira2pr verify-implementation` for code changes. The **supervisor** then judges meaning only, against the state's success criteria, and returns `success`, `failure`, or `escalate`. It does not define the next state; transitions come from the workflow YAML.

Workflow state is the single source of truth and lives at `.jira2pr/state/<TICKET-KEY>.yaml`, independent of the execution platform. Artifacts produced during execution (`requirements.md`, `plan.yaml`, `review.md`, etc.) are stored under `.jira2pr/artifacts/<TICKET-KEY>/`.

**Example feature lifecycle:** `jira-ingest` → `plan` → `implement` → `review` → `submit` → `done` (or `human-review` on escalation). The selected workflow YAML is authoritative. Retries are bounded per state; exhausting retries escalates rather than looping indefinitely.

### State & Artifact Architecture

| Layer | Location | Owner |
|-------|----------|-------|
| **Workflow state** | `.jira2pr/state/<TICKET-KEY>.yaml` | workflow executor; workers read, never write |
| **Artifacts** | `.jira2pr/artifacts/<TICKET-KEY>/<name>.md` | worker assigned to the current state |
| **PR body** | GitHub PR | `pr-author` during `submit` |

The state file is committed with the workflow changes so execution can resume across sessions. On completion, it is archived to `.jira2pr/state/archive/<TICKET-KEY>.yaml`.


### Agent Roster

8 agents are available:

| Agent | Kind | Model | Artifact |
|-------|------|-------|----------|
| **orchestrator** | orchestrator | `GPT-5.6 Luna (copilot)` | — |
| **supervisor** | supervisor | `GPT-5.6 Luna (copilot)` | `supervisor.schema.json` |
| **jira-reader** | worker | `GPT-5.6 Luna (copilot)` | `requirements-schema.md` |
| **researcher** | worker | `GPT-5.6 Luna (copilot)` | `decision-schema.md` |
| **planner** | worker | `Claude Sonnet 5.5 (copilot)` | `plan.schema.yaml` |
| **coder** | worker | `Claude Haiku 5.5 (copilot)` | — |
| **reviewer** | worker | `GPT-6.1 Sol (copilot)` | `review-schema.md` |
| **pr-author** | worker | `Claude Haiku 5.5 (copilot)` | `pr-schema.md` |

### Workflows

| Workflow | Initial State | States |
|----------|---------------|--------|
| `feature` | `preflight` | `preflight`, `jira-ingest`, `plan`, `implement`, `run-tests`, `review`, `submit`, `done`, `human-review` |

### Capabilities

| Capability | Type | Resolution |
|------------|------|------------|
| `diff.read` | context | native platform tool |
| `git.commit` | action | `python3 .jira2pr/runtime/integrations/git.py commit <message> <files_from>` |
| `git.push` | action | `python3 .jira2pr/runtime/integrations/git.py push` |
| `git.status` | context | `python3 .jira2pr/runtime/integrations/git.py status` |
| `jira.read` | context | `python3 .jira2pr/runtime/integrations/jira.py <ticket_key_or_url>` |
| `pr.create` | action | `python3 .jira2pr/runtime/integrations/github.py create --title <title> --body-file <body_file>` |
| `pr.update` | action | `python3 .jira2pr/runtime/integrations/github.py update --pr-number <pr_number> --body-file <body_file>` |
| `test.results` | context | native platform tool |
| `web.search` | context | native platform tool |

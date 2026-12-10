# Jira2PR Platform Architecture Strategy

## Overview

Jira2PR defines platform-independent software-development workflows and runs them through agent CLIs.

**Purpose:** take a JIRA ticket through `jira-ingest → plan → implement ⇄ run-tests → review ⇄ implement → submit` and end with a
pull request, using AI agents under human supervision. Workflows, agents, artifact schemas, capabilities, and execution
defaults are written once in `canonical/`. The `jira2pr` CLI compiles them into a generated package for a target
repository and executes them.

One Python workflow executor (`WorkflowExecutor`) is the only orchestrator. It runs each workflow role through an
**agent-CLI driver**: `copilot-cli` (`copilot -p`) or `claude-code` (`claude -p`). The driver, model, and endpoint for each
role are set in `.jira2pr/config/execution.yaml`, so one run can mix drivers and local or remote models. Three install
shells package the same payload for different entry points: `copilot` (`.github/`), `claude` (`.claude/` + `CLAUDE.md`), and
`runtime` (headless, `AGENTS.md`). Every shell can run headless (`jira2pr run`) or in Steps mode (`jira2pr next` /
`jira2pr record`). See [Platform Support](#platform-support) and
[Current Implementation Status and Known Gaps](#current-implementation-status-and-known-gaps).

**Contents:** [Architectural Layers](#architectural-layers) ·
[Agent Roles](#agent-roles) · [Compiler Layer](#compiler-layer) ·
[Generated Core Package](#generated-core-package) ·
[Platform-Specific Configuration](#platform-specific-configuration) ·
[Capabilities](#capabilities) · [Runtime Layer](#runtime-layer) ·
[Context Strategy](#context-strategy) · [Artifact Architecture](#artifact-architecture) ·
[Artifact Normalization and Validation](#artifact-normalization-and-validation) ·
[Execution Flow](#execution-flow) · [Platform Support](#platform-support) ·
[Workflow DSL Reference](#workflow-dsl-reference) ·
[Runtime Files](#runtime-files-written-per-ticket) · [Safety Boundaries](#safety-boundaries) ·
[Testing](#testing) · [Troubleshooting](#troubleshooting) ·
[Command Reference](#command-reference) ·
[Rules for Coding Agents](#rules-for-coding-agents-working-in-this-repo)

The architecture separates four concerns:

```text
Canonical Definitions
        ↓
Compiler / Install Shells
        ↓
Generated Repository Package
        ↓
Workflow Executor → Agent-CLI Drivers
```

The same canonical workflow therefore runs from any install shell, and with any driver, without redefining its semantics.

The key architectural principle is:

```text
Canonical layer  → defines WHAT the workflow means
Compiler         → determines HOW it is packaged (install shells)
Executor         → owns every transition, validation, retry, and git/PR action
Drivers          → run one role at a time through an agent CLI
```

---

# Architectural Layers

```text
canonical/          # WHAT: platform-agnostic source of truth (data only)
engine/             # HOW: the installable `jira2pr` Python package
├── compiler/       #   canonical → generated repository package
├── jira2pr/        #   CLI entry point (`jira2pr init|check|run|resume|next|record|...`)
├── runtime/        #   workflow executor, drivers, backends, integrations
└── tests/          #   pytest suite (loads canonical/ from the repo root)
docs/               # design notes (this file)
```

## 1. Canonical Layer

The canonical tree defines Jira2PR workflow semantics.

```text
canonical/
├── agents/                     # Agent behavior (one .md per agent + _registry.yaml)
├── artifacts/                  # Artifact contracts / schemas (incl. supervisor.schema.json)
├── capabilities.yaml           # Logical external capabilities
├── execution.yaml              # Default drivers, role → model maps, implement strategy, verification
├── workflows/                  # Workflow state machines
│   ├── feature.workflow.yaml
│   ├── bugfix.workflow.yaml        # currently an empty placeholder
│   ├── scope-creep.workflow.yaml   # currently an empty placeholder
│   └── shared/
│       ├── workers.yaml            # worker → capabilities / actions / delegation
│       ├── success-criteria.yaml   # state criteria labels
│       ├── supervisor.yaml         # supervisor output contract + evaluation rules
│       └── execution-policy.yaml   # retry / escalation / terminal policy
├── state/                      # Workflow state template
├── platform-extras/            # Per-shell inputs (frontmatter models.yaml, README templates)
├── project-instructions.md     # Template for the target repo's agent instructions
└── .env.example                # Credential template copied to the target repo
```

The canonical layer answers:

```text
Who performs work?          → agents/
What gets produced?         → artifacts/
When does work happen?      → workflows/*.workflow.yaml
What can workers access?    → capabilities.yaml + workflows/shared/workers.yaml
How is work judged?         → workflows/shared/success-criteria.yaml + supervisor.yaml
How is retry/escalation?    → workflows/shared/execution-policy.yaml
Which CLI and model run it? → execution.yaml
How is execution tracked?   → state/
```

Workflow semantics must remain independent of Copilot, Claude Code, OpenCode, or future platforms and drivers.

For example:

```text
canonical/agents/planner.md
```

defines planner behavior.

```text
canonical/artifacts/plan.schema.yaml
```

defines the machine-readable planning contract.

```text
canonical/workflows/feature.workflow.yaml
```

determines when the planner runs and what happens after it succeeds, fails, or escalates.

---

# Agent Roles

Jira2PR deliberately separates doing work, evaluating work, and driving workflow state.

## Workers

Workers perform domain-specific work.

Examples:

```text
jira-reader
researcher
planner
coder
reviewer
pr-author
```

Workers never control workflow transitions.

Workers never directly modify workflow state.

## Supervisor

The supervisor is an evaluator.

It evaluates the output of the current state against that state's resolved success criteria and replies with one JSON
object matching `artifacts/supervisor.schema.json`:

```json
{
  "outcome": "success|failure|escalate",
  "reason": "...",
  "feedback": "...",
  "violations": []
}
```

Structure is checked deterministically before the supervisor runs, so the supervisor judges meaning only. It never
fails an artifact for formatting, section order, or wording.

The supervisor does not choose the next state.

For example:

```text
Supervisor
    ↓
outcome = failure

Workflow definition
    ↓
failure → plan
```

## Orchestrator

The Python `WorkflowExecutor` is the only component that interprets workflow state. It invokes workers, invokes the
supervisor, applies workflow-defined transitions, and persists state, whatever the install shell or driver:

```text
loads current state
    ↓
invokes worker (through a driver)
    ↓
validates output deterministically
    ↓
invokes supervisor (where the state needs one)
    ↓
applies workflow-defined transition
    ↓
persists state
```

The `orchestrator` agent exists only in the IDE shells (Copilot and Claude Code). It is a relay, not a state machine,
and has two modes (`canonical/agents/orchestrator.md`):

- **Delegate** (default): run `jira2pr run <workflow> <TICKET>` (or `jira2pr resume <TICKET>`) in the terminal and report
  the result.
- **Steps** (visible sub-agents): loop `jira2pr next` → invoke the named sub-agent with `message` verbatim (for `evaluate`,
  save the supervisor's reply to `decision_file`) → `jira2pr record`, until the action is `done`.

The orchestrator never edits files, judges output, retries on its own, or applies transitions. The core package does
not emit an orchestrator role body (`.jira2pr/agents/` has none), and the headless `runtime` shell has no orchestrator.

---

---

# Compiler Layer

The compiler lives under:

```text
engine/compiler/
└── assembler/
    ├── base.py
    ├── core_package.py
    ├── dsl_parser.py
    ├── model.py
    ├── registry.py
    ├── templates.py
    ├── validator.py
    ├── writer.py
    └── platforms/
        ├── __init__.py                 # PLATFORMS registry (claude, copilot, runtime)
        ├── claude.py                   # Claude Code install shell
        ├── copilot.py                  # GitHub Copilot install shell
        ├── runtime.py                  # headless install shell
        └── _opencode_quarantined.py    # pre-DSL OpenCode adapter (not imported)
```

The compiler pipeline is conceptually:

```text
canonical
    ↓
parse
    ↓
typed DSL model
    ↓
cross-reference validation
    ↓
core payload + install shell
    ↓
generated repository assets
```

`CanonicalRegistry` loads canonical definitions (including `execution.yaml` as `execution_defaults`) but does not
contain platform execution logic.

Install shells own platform-specific packaging decisions. `templates.render_role_body()` renders every role body with
its artifact schema inlined under `## Output Schema`, so the role instructions and the exact output format travel
together in every shell.

---

# Generated Core Package

Every install shell first emits the shared Jira2PR payload (`assemble_core()`) under:

```text
.jira2pr/
```

Typical contents include:

```text
.jira2pr/
├── agents/              # role bodies with schemas inlined; instructions for every driver (no orchestrator)
├── artifacts/           # schemas (copied) + per-ticket artifacts <TICKET>/ (written at runtime)
├── capabilities.yaml
├── config/
│   └── execution.yaml   # default_driver, role → model maps, endpoints, roles, verification
├── config.yaml          # generated_by, generator_version, platform, agents
├── context/             # per-ticket evidence/context files (written at runtime)
├── logs/                # runtime logs and logs/agents/ driver transcripts (written at runtime)
├── runtime/
│   └── integrations/    # jira.py, git.py, github.py (copied from engine/runtime/integrations)
├── state/               # workflow-state.template.yaml + <TICKET>.yaml (written at runtime)
├── workflows/           # copied verbatim from canonical/workflows
└── .manifest.json       # list of generated files, used for pruning
```

`config/execution.yaml` is `canonical/execution.yaml` with `default_driver` set by the shell (`copilot` and `runtime` →
`copilot-cli`, `claude` → `claude-code`). Re-running `jira2pr init` regenerates it.

Only the compiler-written files are tracked in `.manifest.json`; per-ticket data under `artifacts/<TICKET>/`, `context/`,
`state/<TICKET>.yaml` and `logs/` is runtime data and is never touched by `jira2pr init`.

The important rule is:

> Workflow state and workflow artifacts live under `.jira2pr/`, not under a platform-specific directory.

This allows execution state to survive platform and driver changes.

---

# Platform-Specific Configuration

Model selection is not part of workflow semantics.

Different models have different strengths across:

```text
reasoning
coding
instruction following
structured output
tool-use reliability inside an agent CLI
context tolerance
cost
latency
```

Therefore models map to roles per driver, in `canonical/execution.yaml` (copied to `.jira2pr/config/execution.yaml`):

```yaml
implement_strategy: plan          # plan | task (see "Implement state")
timeout_seconds: 1800

drivers:
  copilot-cli:
    models:
      jira-reader: gpt-6-luna
      planner: claude-sonnet-5.5
      coder: claude-haiku-5.5
      reviewer: gpt-6.1-sol
      supervisor: claude-haiku-5.5
      # researcher, pr-author ...
    extra_args: []
  claude-code:
    models:
      planner: opus
      coder: sonnet
      reviewer: opus
      supervisor: haiku
      # jira-reader, researcher, pr-author ...
    extra_args: []

endpoints: {}
roles: {}

verification:
  test_command: make test
  lint_command: make lint
  lint_fix_command: uv run ruff check --fix   # optional; the plan's files are appended; empty disables

scope:
  blocked_paths: []        # extra globs always reverted (changes outside plan.yaml are recorded, never limited)
```

Roles can be mixed across drivers, models, and endpoints with `endpoints` and `roles`:

```yaml
endpoints:
  local-ollama: {kind: ollama, base_url: http://127.0.0.1:11434}
roles:
  coder: {driver: copilot-cli, model: qwen3-coder:30b, endpoint: local-ollama}
  reviewer: {driver: claude-code}            # model from drivers.claude-code.models.reviewer
```

A role override may set `driver`, `model`, `endpoint`, `max_turns`, and `timeout_seconds`. Without `model`, the role's
driver supplies it from `drivers.<driver>.models`. `jira2pr run|resume|record --driver <name>` replaces the default
driver for every role and drops per-role `driver` overrides (`ExecutionConfig.with_driver()`).

Endpoint kinds:

| Kind | `copilot-cli` | `claude-code` |
|------|---------------|---------------|
| `ollama` | `OLLAMA_HOST=<base_url>` | `ANTHROPIC_BASE_URL=<base_url>`, `ANTHROPIC_AUTH_TOKEN` (default `ollama`), `ANTHROPIC_API_KEY=""` |
| `anthropic` | — | same variables as `ollama` |
| `copilot-providers` | `COPILOT_PROVIDERS_CONFIG=<providers_config>` | — |

Any endpoint may also set `env:` variables that are passed to the CLI process verbatim.

`canonical/platform-extras/<platform>/models.yaml` exists only for the IDE shells (`copilot`, `claude`). It sets the
`model:` frontmatter of the generated sub-agents for interactive sessions, including the `orchestrator`. Headless and
Steps-mode runs always use `execution.yaml`. The `runtime` shell has no `models.yaml`.

The validator (`_check_platform_models`) requires a non-empty model for every non-orchestrator role on every known
driver (`copilot-cli`, `claude-code`), a valid `implement_strategy`, and, when the shell has a `models.yaml`, a model for
every agent.

---

# Capabilities

Canonical capabilities describe logical operations, not implementation paths.

Example:

```yaml
jira.read:
  description: Fetch and parse a JIRA issue
  type: context
  binding:
    kind: script
    handler: jira
```

The canonical layer knows:

```text
jira.read → jira handler
```

but does not hardcode:

```text
.jira2pr/runtime/integrations/jira.py
```

The executor and the install shells resolve logical handlers to concrete implementations.

Examples:

```text
jira.read
    ↓
WorkflowExecutor (every shell, every driver)
    ↓
runtime.capabilities.resolve() → python3 .jira2pr/runtime/integrations/jira.py ...
    ↓
output saved as a read-only context file for the worker

jira.read
    ↓
Copilot IDE shell
    ↓
generated instructions listing the same script
(.github/instructions/capabilities.instructions.md)
```

Two binding kinds exist:

| Kind | Meaning | Examples |
|------|---------|----------|
| `script` | Resolved to a named handler (`jira`, `git`, `github`) → a script under `.jira2pr/runtime/integrations/` | `jira.read`, `git.status`, `git.commit`, `git.push`, `pr.create`, `pr.update` |
| `native` | Fulfilled by a tool inside the agent CLI (web fetch, diff view, test results) | `web.search`, `diff.read`, `test.results` |

Capability `type` is `context` (read-only, resolved before a worker runs) or `action` (mutating, executed by the
executor after a worker's output is validated). `workflows/shared/workers.yaml` declares which capabilities each worker
may use (`runtime_context`, `actions`) and which workers it may delegate to (`can_delegate`).

Context capabilities also widen the role's driver tools (`worker_invoker.CAPABILITY_TOOLS`): `web.search` adds
`web.fetch`, and `diff.read` / `git.status` add `shell.git-read`. Action capabilities are never given to an agent: git
commits, pushes, and pull requests are executor-owned.

---

# Runtime Layer

The runtime lives under:

```text
engine/runtime/
├── artifacts/
├── backends/
├── capabilities.py
├── drivers/
├── integrations/
└── workflow/
```

Current responsibilities are separated into several areas.

## Drivers and backends

```text
runtime/drivers/
├── __init__.py       # DRIVERS registry + create_driver()
├── base.py           # Driver, AgentInvocation, Endpoint, tool vocabulary
├── config.py         # ExecutionConfig / RoleSettings (execution.yaml)
├── copilot_cli.py    # CopilotCliDriver   (copilot -p)
└── claude_code.py    # ClaudeCodeDriver   (claude -p)

runtime/backends/
├── base.py           # AgentBackend interface
├── driver_backend.py # DriverBackend: prompts per role, routes roles to drivers
└── mock.py           # MockBackend: offline test double
```

### Driver contract

A driver turns one platform-neutral `AgentInvocation` (role, model, message, repo root, tools, instructions file,
allowed shell commands, optional JSON Schema, endpoint, timeout, max turns, extra args) into a non-interactive CLI call
and returns the agent's final reply. `Driver.run()` runs the command in the repository root, writes a transcript to
`.jira2pr/logs/agents/<timestamp>-<role>-<driver>.log`, and raises:

- `AgentInvocationError` for run-time failures (timeout, non-zero exit, CLI-reported error). The workflow counts it as a
  failed attempt of the current state (`llm-error`).
- `DriverUnavailableError` when the driver cannot run at all: CLI not on `PATH`, unknown driver, or a failure whose
  text matches `Driver.unavailable_markers` (for example "not logged in"). It stops the run instead of consuming
  worker retries.

Drivers never decide workflow outcomes; the executor validates everything an agent produces.

Canonical tool vocabulary, mapped to CLI permissions by each driver:

| Tool | Meaning |
|------|---------|
| `fs.read` | read files in the workspace |
| `fs.write` | create and edit files (scope enforced by the executor) |
| `shell.run` | run the commands in `AgentInvocation.shell_commands`, allowed by prefix (`command_prefix()`, e.g. `jira2pr validate-artifact`) |
| `shell.git-read` | read-only git (`git diff`, `git status`, `git log`, `git show`) |
| `web.fetch` | fetch web pages |

`git push`, `git commit`, `git reset`, `git checkout`, `git rebase`, and `gh` are always denied whenever a shell is
available.

**`copilot-cli`** (`CopilotCliDriver`):

```text
copilot -p <message> --model <model> --no-ask-user --silent --add-dir <repo>
        --allow-tool 'write(<abs path>)' ...      # one rule per write_scope path; a directory (the repo root) becomes 'write(<dir>/**)'
        --allow-tool 'shell(<name>:*)' ...        # shell.run command names, git-read prefixes
        --deny-tool 'shell(git push)' ... --deny-tool 'shell(gh:*)'
        (--deny-tool shell when no shell tool is granted)
        [--allow-all-urls]                        # web.fetch
```

The role instructions are prepended to the prompt inside `<role-instructions>`. The reply is stdout. Endpoints map to
`OLLAMA_HOST` or `COPILOT_PROVIDERS_CONFIG`. The Copilot CLI has no schema-enforced output, so structured replies are
parsed from text (see below).

**`claude-code`** (`ClaudeCodeDriver`):

```text
claude -p --model <model> --output-format json --permission-mode dontAsk --add-dir <repo>
       --tools Read,Glob,Grep[,Edit,Write][,Bash][,WebFetch]
       --allowedTools <same, with Bash(<command prefix>:*) rules>
       --disallowedTools 'Bash(git push:*)',...,'Bash(gh:*)'
       [--append-system-prompt-file <role body>] [--json-schema <schema>] [--max-turns N]
```

The prompt is sent on stdin. `--permission-mode dontAsk` denies anything not explicitly allowed. The driver reads
`result` (or `structured_output` when `--json-schema` was given) from the JSON envelope and raises on `is_error`.
Endpoints map to `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, and an empty `ANTHROPIC_API_KEY`.

### Backends

The executor and invokers describe *what* a role must do through the abstract `AgentBackend` interface
(`backends/base.py`):

```text
produce_artifact()     # write one workflow artifact to output_file
produce_structured()   # write a JSON object matching a JSON Schema (supervisor)
edit_repository()      # edit the given repository files; `brief` describes the work
fix_repository()       # fix failing tests/lint from verification feedback (default: edit_repository)
```

The executor re-verifies after every call and owns the attempt budget, so a backend performs one attempt per call.

Implementations:

| Backend | Role |
|---------|------|
| `DriverBackend` | Default. Builds the prompt and tool set for each role, resolves the role's driver, model, and endpoint from `ExecutionConfig`, and runs it |
| `MockBackend` | Deterministic, offline (`--driver mock`); chooses output by file name |
| `_CaptureBackend` (`executor.py`) | A `DriverBackend` that records the first invocation instead of running it; used by `jira2pr next` |

`DriverBackend` prompts (the same text is returned by `jira2pr next`, so every mode gives a role identical
instructions):

- **Artifact roles** (`produce_artifact`): read list, any `*-feedback.json` from a rejected attempt (correct the existing
  file rather than start over), then "write the artifact to exactly this path" with the file-editing tool, with no
  preamble or outer fence and no other file changes. The role must then run `jira2pr validate-artifact <path> --fix`
  until it prints OK; that is its only shell command. Tools: `fs.read`, `fs.write` (scoped to the output file),
  `shell.run` limited to that command, plus capability tools.
- **Coder** (`edit_repository` / `fix_repository`): read list, feedback, the brief (in plan mode the plan checklist from
  `plan_brief()`, plus open review findings), the exact list of files it may create, edit, or delete, and the commands to
  run before finishing: the configured test and lint commands and `jira2pr verify-implementation`. Git commits, pushes,
  and pull requests are forbidden. Tools: `fs.read`, `fs.write`, `shell.run` limited to those commands.
- **Supervisor** (`produce_structured`): read list plus "reply with ONLY one JSON object that matches this JSON Schema".
  Tools: `fs.read` only. On `claude-code` the schema is also passed with `--json-schema`. The reply is parsed
  (bare, fenced, or embedded object) and checked for required keys. If that fails, the backend re-asks once with the
  error. A second failure leaves the raw reply in the decision file, which the supervisor invoker treats as `failure`.

**Scope enforcement.** Every write-capable run is wrapped in `task_scope.capture_scope()` /
`revert_out_of_scope()`. An artifact worker's changes outside its artifact are reverted and logged. A coder's changes
outside the plan are recorded (see **Unplanned changes**); only protected paths and symlinks pointing outside the
repository are reverted. Runtime data that jira2pr writes while an agent runs (`.jira2pr/logs/`, `.jira2pr/context/`,
`.jira2pr/state/`) is never reverted.

## Integrations

```text
runtime/integrations/
├── jira.py
├── git.py
└── github.py
```

These provide deterministic external operations.

Examples:

```text
Fetch JIRA
Read git status
Commit
Push
Create/update PR
```

They are not AI agents, and only the executor runs the mutating ones.

## Workflow Engine

```text
runtime/workflow/
├── action_executor.py      # runs action capabilities (git.commit/push, pr.create/update)
├── context_strategy.py     # optional-context selection per worker
├── evidence.py             # git diff + lint-fix/test/lint evidence for run-tests/review
├── executor.py             # WorkflowExecutor: run/step loop and next/record step protocol
├── feedback.py             # WorkerFeedback and review findings passed to the next attempt
├── loader.py               # RuntimeProject: loads .jira2pr/ (incl. config/execution.yaml)
├── repository_context.py   # git ls-files repository file inventory (planner)
├── review.py               # parses the reviewer's `review-verdict` block
├── state_manager.py        # atomic read/write of state/<TICKET>.yaml
├── supervisor_invoker.py   # prepare_supervisor / read_decision → success|failure|escalate
├── task_scope.py           # capture_scope / revert_out_of_scope around write-capable runs
├── transitions.py          # pure transition/retry/escalation logic (cycle budgets)
├── verification.py         # implementation baseline, check_scope, verify_implementation
└── worker_invoker.py       # artifact workers (finalize_artifact), coder strategies, fix passes
```

The workflow engine is responsible for:

```text
Load workflow and execution config
Load persisted state
Resolve workers
Resolve context
Invoke workers (through the backend) or hand them to an external orchestrator
Normalize/validate artifacts and check implementation scope
Invoke supervisor
Apply workflow transitions
Run action capabilities
Track retry counters and state visits
Persist state
Resume execution
```

---

# Context Strategy

Not all context should be supplied to every agent.

Jira2PR distinguishes three categories:

```text
Workflow-required context
    → state.consumes

Capability-required context
    → worker.runtime_context

Optional execution context
    → ContextStrategy
```

Required context must never be removed by context optimization.

Optional context may be included selectively to control context size and model reliability.

Agents run inside an agent CLI and can read the repository themselves, so context is passed as a list of files to read,
not inlined into the prompt. For example:

```text
jira-reader
    ↓
jira-reader.md (schema inlined)
JIRA ticket context

planner
    ↓
planner.md (schema inlined)
requirements.md, decisions/*.md
repository-map.txt (git ls-files inventory)
project instructions

coder
    ↓
coder.md
plan.yaml, decisions/*.md, review.md (after a review)
plan checklist + editable file list (in the prompt)
project instructions
implement-feedback.json, test/lint results (on retries)

reviewer
    ↓
reviewer.md (schema inlined)
requirements.md, plan.yaml
implementation-diff.patch, test-results.txt, lint-results.txt

supervisor
    ↓
supervisor.md
supervisor contract
state-specific criteria
state artifacts
```

A `*-feedback.json` file addressed to the state is added whenever one exists.

---

# Artifact Architecture

Jira2PR distinguishes human-oriented artifacts from machine-executed contracts.

## Document Artifacts

Examples:

```text
requirements.md
review.md
pr-description.md
decision-schema.md
```

These primarily communicate information between agents and humans.

## Executable Planning Contract

The implementation plan is:

```text
plan.yaml
```

rather than free-form Markdown.

Example:

```yaml
version: 1

summary: >
  Support multiple input CSV files.

tasks:
  - id: T1
    file_path: tools/example/main.py
    edit_mode: modify
    instructions: >
      Normalize the input configuration so that both a single path
      and a list of paths are supported.
    dependencies: []

tests:
  - id: TEST1
    file_path: tests/test_main.py
    edit_mode: modify
    instructions: >
      Add tests for single-file and multi-file input.
    verifies:
      - Single-file behavior remains backward compatible.
      - Multiple files are processed together.
    dependencies: [T1]

constraints:
  - Preserve existing behavior.

out_of_scope: []
```

`plan.yaml` acts as a machine-readable contract between the planner, the executor, and the coder.

The executor can deterministically derive:

```text
task order
file paths (the coder's write scope)
edit modes
task dependencies
editing instructions
test expectations
```

without parsing free-form Markdown.

The authoritative schema is `canonical/artifacts/plan.schema.yaml`. Both `tasks` and `tests` entries
operate on exactly one repository file (`file_path`), and `edit_mode` is `create | modify | delete`
for tasks and `create | modify` for tests.

The supervisor's reply is also a contract: `canonical/artifacts/supervisor.schema.json` (JSON Schema with required
`outcome`, `reason`, `feedback`, `violations` and no additional properties).

---

# Artifact Normalization and Validation

Generated artifacts pass through deterministic processing before semantic evaluation.

```text
Worker
    ↓ Generated artifact
    ↓
Normalize
    ↓
Structural validator
    ↓
Supervisor (only for supervised states)
```

The same processing runs in every execution mode: `finalize_artifact()` is shared by `jira2pr run` and
`jira2pr record`, and workers can run it on their own output with `jira2pr validate-artifact <path> --fix`.

Runtime artifact processing lives under:

```text
runtime/artifacts/
├── normalizer.py
└── validator.py
```

## Normalizer

The normalizer removes wrapping that models commonly add. It never changes content:

- YAML artifacts: an outer Markdown code fence.
- Markdown artifacts: an outer `markdown`/`md` code fence and any preamble text before the first heading.

Example:

````text
```yaml
version: 1
...
```
````

becomes plain YAML:

```yaml
version: 1
...
```

It also normalizes the trailing newline.

## Structural Validator

`validate_artifact()` dispatches by artifact name:

| Artifact | Checks |
|----------|--------|
| `plan.yaml` | `validate_plan()` (below) |
| `review.md` | the trailing `review-verdict` block parses; finding files must be `plan.yaml` `file_path`s when a sibling `plan.yaml` exists |
| `requirements.md` | starts with a Markdown heading; has `## Requirements` |
| `pr-description.md` | starts with a Markdown heading; has `## Summary`; ends with a valid `pr-actions` block |
| anything else | non-empty |

`validate_plan()` parses the YAML and enforces, deterministically:

- `version: 1`, and non-empty `tasks` **and** `tests` lists
- unique, non-empty IDs across tasks and tests
- non-empty `instructions`; `dependencies` is a list of IDs that were already defined earlier
- `edit_mode` in `create|modify|delete` for tasks and `create|modify` for tests; `tests` entries need a
  non-empty `verifies` list
- `file_path` stays inside the repository root
- filesystem consistency: `modify`/`delete` targets must **exist**, `create` targets must **not** exist
  (`validate-artifact --implemented` skips this after implementation started)

A failure raises `ArtifactValidationError`. `finalize_artifact()` converts it into `WorkerOutputError` with source
`artifact-validation`, and the executor maps that to the outcome **`invalid_output`**. It routes to the state's
`transitions.invalid_output` when declared, otherwise it behaves like `failure`. The feedback is written to
`<state>-feedback.json`, so the next attempt sees exactly what was wrong. The supervisor is never asked to judge
structurally invalid output.

Trailing fenced blocks parsed by deterministic gates:

| Artifact | Block | Parsed by | Required keys |
|----------|-------|-----------|---------------|
| `review.md` | ```` ```review-verdict ```` | `runtime/workflow/review.py` | `verdict` (`approve\|changes_requested\|escalate`), `reason`, and `findings` (`file` + `instruction`, required for `changes_requested`; each `file` must be a `plan.yaml` `file_path`) |
| `pr-description.md` | ```` ```pr-actions ```` | `artifacts/validator.parse_pr_actions` | `commit_message`; optional `pr_title` |

---

# Execution Flow

`jira2pr run feature PROJ-123` creates the state and calls `WorkflowExecutor.run()`, which calls `step()` until the
current state is terminal. Each `step()` is one state visit:

```text
load state/<TICKET>.yaml (or create it at initial_state)
    ↓
step():
    ├─ terminal state? → set status completed|escalated, stop
    ├─ waiting for approval? → stop (status awaiting_approval; see "Plan approval")
    ├─ enforce max_total_iterations (else escalate)
    ├─ count the visit (total_iterations, attempt = visit number of the state)
    ├─ invoke worker through the backend (role → driver/model from execution.yaml)   [kind: worker]
    │     ├─ state.produces non-empty → artifact worker → normalize → validate (finalize_artifact)
    │     └─ state.produces empty     → coder: plan pass, task-by-task, or a fix pass
    │                                    (protected-path reverts + empty-diff check)
    ├─ evaluate (see "Who judges what")
    │     ├─ kind: preflight    → test command on the unmodified repository (failure escalates)
    │     ├─ kind: verification → verify_implementation (lint-fix + tests + lint; reports scope)
    │     ├─ reviewer           → review-verdict block
    │     ├─ supervised state   → supervisor via the backend
    │     └─ validation.supervisor: false → success
    ├─ transitions.next_state(outcome, retry_counts)
    ├─ write failure feedback to the transition target (e.g. implement-feedback.json)
    ├─ run the worker's declared actions on success (pr-author only)
    └─ persist state
```

`WorkerOutputError` from the worker skips evaluation: source `artifact-validation` becomes `invalid_output`, every
other source (`llm-error`, `empty-diff`, `verification`) becomes `failure`.

## Who judges what

| State | Worker | Judged by |
|-------|--------|-----------|
| `jira-ingest` | jira-reader | deterministic validator (`requirements.md`), then supervisor on meaning only (criteria `jira-ingest`) |
| `plan` | planner | deterministic validator (`validate_plan`), then supervisor on meaning only (criteria `planning`) |
| `implement` | coder | `validation.supervisor: false`. Changes outside the plan and plan tasks whose file is unchanged are recorded for the reviewer, never failures. **Only** an attempt that changed nothing anywhere in the repository fails (`empty-diff`), and so does a driver failure (`llm-error`). Otherwise the next state, `run-tests`, judges the result |
| `run-tests` | none (`kind: verification`) | `verify_implementation()`: `check_scope()` settles the changes outside the plan (protected paths reverted, the rest recorded) and writes `unplanned-changes.md`; then the optional `lint_fix_command`, then the test and lint commands. Only failing tests or lint fail it. Pass → `review`. Fail → `implement` with the reasons as feedback |
| `review` | reviewer | the reviewer's trailing `review-verdict` block: `approve` → success, `escalate` → escalate, `changes_requested` → failure to `implement` with one finding per file (`file` + `instruction`). The review must mention every unplanned file and every unchanged plan task, or it is `invalid_output` and re-runs `review`. A missing or malformed block, or an unknown file, is also `invalid_output` |
| `submit` | pr-author | deterministic validation of `pr-description.md` (sections and `pr-actions` block), then action execution (`git.commit`, `git.push`, `pr.create`/`pr.update`). `validation.supervisor: false`: no supervisor |

## Implement state: plan and task strategies

`implement_strategy` in `execution.yaml` selects how the coder works. Both strategies run inside the one `implement`
state, and both start by writing the implementation baseline.

**Baseline.** At the first `implement` visit, `ensure_baseline()` writes `context/<TICKET>/implement-baseline.json`:
the files already dirty before implementation (ignored by scope checks) and a digest of every plan target. It is written
once per ticket, so retries and review cycles are judged against the original repository. Files under `.jira2pr/` are
always ignored.

**`plan` (default).** `_invoke_plan_pass()` runs the coder once over the whole plan:

```text
read-only:  coder.md + plan.yaml + decisions + review.md + project instructions + feedback
prompt:     plan_brief(): every task and test as a checklist (id, edit_mode, file_path),
            plus open review findings when re-entered after review
editable:   every distinct plan file_path
commands:   test_command, lint_command, jira2pr verify-implementation
```

Afterwards the executor:

1. records the changes outside the plan files for the reviewer (`deviations.py`). Protected paths and symlinks that
   point outside the repository are reverted, silently;
2. fails with `empty-diff` only if nothing changed anywhere in the repository in this attempt, unless the previous
   attempt failed with `llm-error` or `empty-diff`, earlier work is on disk (a plan file or a recorded deviation changed),
   and no review finding is open. Then the earlier work stands, and the attempt succeeds.

Plan tasks whose file is unchanged are not checked here. They are listed for the reviewer (see **Unplanned changes**).

**`task`.** `_invoke_repository_worker()` runs the coder once per plan task, for models that edit one file reliably. Each
call gets a small `coder-task-<id>.yaml` context file, the files of the task's dependencies as read-only context, and
one primary file. After each task the changes outside the plan are recorded. A task whose file stays unchanged is not
a failure; the attempt-level `empty-diff` check applies to the whole attempt. A driver failure inside a task (`llm-error`)
carries `resume_from: <task>`: the retry resumes at that task, and earlier tasks keep their edits. When re-entered with
review findings, only tasks whose `file_path` has an open finding run, with the finding instructions in their context.

Both checks verify that the coder changed the planned files and only tolerated extras. They do not verify that it did
what the plan asked. `run-tests` catches gaps the tests exercise, and `review` judges the combined change using
`implementation-diff.patch` and `unplanned-changes.md`. The commit manifest (plan files plus kept deviations) is the
last check on scope.

**Plan guidance and write access.** `plan.yaml` is guidance. The coder's primary files are the plan's `file_path`
targets (`AgentInvocation.edit_files`), but a coder may write any file inside the repository (`AgentInvocation.write_scope`
is the repository root; Copilot CLI receives `--allow-tool 'write(<repo>/**)'`). It may never write outside the
repository.

**Unplanned changes.** Every changed file outside the plan is recorded, with no limit on how many:

1. protected paths (`.jira2pr/`, CI config such as `.github/workflows/`, `.env*` except templates, key files, and
   `scope.blocked_paths`) and symlinks that point outside the repository are reverted silently and logged;
2. a deleted file is recorded as `deleted`; a lockfile next to a changed manifest is labelled `lockfile` (for example
   `uv.lock` for `pyproject.toml`, `package-lock.json`, `Cargo.lock`, `go.sum`);
3. every other file is recorded as `unplanned`.

Recorded files go to `deviations.json`, become primary files in later attempts, and are committed with the plan.
`run-tests` writes `unplanned-changes.md`: each unplanned file with its diff (test files are marked so the reviewer
checks that no assertion was weakened; lockfile diffs are omitted), then every plan task whose file is unchanged with its
`instructions`. The reviewer must mention each unplanned file and each unchanged task in `review.md`, accepting or
rejecting it; otherwise the review is `invalid_output`. The reviewer rejects a file with a finding naming it, and the
PR author lists both kinds in the PR. A deviation the coder later reverts drops out of the commit. In the step protocol,
`jira2pr record` applies the same policy.

**Fix pass (both strategies).** When `implement` is re-entered with `verification` feedback (failing tests or lint from
`run-tests`), the coder runs one `fix_repository()` call with `test-results.txt` and `lint-results.txt` as read-only
context. The fix may change any file in the repository. If the fix changes nothing anywhere in the repository, the attempt
fails as `verification` again, keeping the original details.

**Review findings.** Every finding is kept in `<state>-findings.json` with a `status`:

- `pending` when the review writes it.
- `addressed` when the coder pass (plan mode), the task (task mode), or a fix pass covering its file completes.
- `reopened` when a failing `run-tests` follows, because addressed changes can no longer be trusted.

Only `pending` and `reopened` findings are open. When `implement` succeeds, the file moves to
`context/<TICKET>/archive/<state>-findings-<n>.json`, so each review cycle keeps its record. `state/<TICKET>.yaml` has an
`open_findings` list (`state`, `file`, `instruction`, `status`), refreshed after every attempt.

The feedback file `implement-feedback.json` is read-only context in every mode. It is cleared when `implement`
succeeds. When the run escalates, the feedback stays with the failing state, so the file describes the latest failure.

## Implement ⇄ run-tests ⇄ review loop

The loop is declared in the workflow DSL, not in code. Each failing edge goes back to `implement`:

- `implement` → `run-tests` on success.
- `run-tests` → `review` on success. On failure, → `implement` with the verification reasons as feedback.
- `review` → `submit` on `approve`. On `changes_requested`, → `implement` with the review findings as feedback.
  A malformed `review.md` (no valid verdict) is `invalid_output` and goes back to `review` (`invalid_output: review`).
- `run-tests` failures and `review`'s `changes_requested` both draw from the shared budget `implement-cycle`
  (`budgets: {implement-cycle: 5}`). The fifth such failure escalates to `human-review`. The budget is cumulative
  for the run and is not reset on forward progress.
- `review`'s `max_attempts: 3` bounds malformed `review.md` (`invalid_output`, a self-loop). It is separate from the shared budget.
- `implement` (`max_attempts: 4`) bounds the coder's own failures. In plan mode they share one counter, `implement`. In
  task mode, task-level failures use a counter per task, `implement:<task>`. See "Counting retry attempts".
- The coder may run the test and lint commands and `jira2pr verify-implementation` itself, but `run-tests` always
  re-verifies, so an agent cannot mark a run as passing on its own.

## Retry and escalation

Defined by `workflows/shared/execution-policy.yaml` and each state's `retry` / `transitions`:

- `retry.max_attempts` bounds a state's own failures: self-loops, and cross-state failures from a state that declares
  `max_attempts` explicitly. Exhaustion escalates (`on_exhaustion: escalate`). If a state declares neither `max_attempts`
  nor `budget`, the policy default (`default_max_attempts`, 1) applies to self-loops only.
- `retry.budget: <name>` draws a state's `failure` outcomes from a shared workflow budget (`budgets:`) instead of its own
  counter. `invalid_output` always uses the state's own counter.
- `retry.max_total_iterations` (workflow override, else policy default) bounds total state visits. A `{base, per_task}`
  override scales the cap with plan size: `base + per_task × N`, where N counts the tasks and tests in `plan.yaml`.
- `escalate` always routes to the terminal `human-review` state (status `escalated`).
- `done` is the terminal success state (status `completed`).

### Counting retry attempts

Every failure increments exactly one counter in `retry_counts`. Counters are keyed by state name, budget name, or, for
task-mode task failures, `<state>:<task>`.

1. A `failure` from a state with `retry.budget` increments that budget, whatever the failure target. Failures from
   `run-tests` and `review` (`changes_requested`) both increment `implement-cycle`.
2. In task mode, a task-level failure in `implement` (`llm-error`, with `resume_from`) increments that task's own counter,
   `implement:<task>`, so a failure in one task does not use up another task's retries.
3. Otherwise, a self-loop failure, an `invalid_output`, or a cross-state failure from a state with `max_attempts`
   increments the state's own counter. This covers every plan-mode `implement` failure (`llm-error`, `empty-diff`), a
   fix pass that changes nothing (`verification`), and a malformed `review.md` (`review`).
4. Any other cross-state failure is plain routing and increments nothing.

Counters are cumulative for the run. Nothing resets them on forward progress. When a counter reaches its limit, the
transition escalates to `human-review`.

The canonical `feature` workflow counts as follows:

| Failure | Mode | Counter | Limit |
|---------|------|---------|-------|
| `preflight` test command fails on the unmodified repository | all | none: escalates at once | — |
| `jira-ingest` invalid `requirements.md` or supervisor `failure` (self-loop) | all | `jira-ingest` | 2 |
| `plan` invalid `plan.yaml` or supervisor `failure` (self-loop) | all | `plan` | 3 |
| `implement` `llm-error`, `empty-diff` (nothing changed anywhere), or a no-change fix pass | plan (default) | `implement` | 4 |
| `implement` task-level `llm-error` | task | `implement:<task>` | 4 per task |
| `implement` fix-pass failure, or a task-mode zero-change attempt (`empty-diff`) | task | `implement` | 4 |
| `run-tests` verification failed (`→ implement`) | all | `implement-cycle` | 5, shared |
| `review` `changes_requested` (`→ implement`) | all | `implement-cycle` | 5, shared |
| `review` malformed `review.md` (`invalid_output`, self-loop) | all | `review` | 3 |
| `submit` invalid `pr-description.md` (self-loop, no `max_attempts`) | all | `submit` | 1 (policy default): the first failure escalates |

The Steps protocol (`jira2pr next` / `record`) always uses plan mode, so only the plan-mode rows apply to it.

The `attempt` number in logs, history, and feedback files is the visit number of the state in the run. It is not the
counter value. A shared budget therefore does not make `attempt` look like a per-state retry count. Total visits are
also capped by `max_total_iterations` (10 + 2 × plan task count in the canonical workflow). A full implement → run-tests → review cycle costs
3 visits, and each counted cycle adds 3. Five shared cycles plus the first pass need about 22 visits, which requires a plan of at least 6 tasks (10 + 2 × 6 = 22). Smaller plans hit the cap before the shared budget is exhausted, which is intended. The remaining headroom covers `plan` and `jira-ingest` retries.

Some errors are not counted. They stop the run, and `jira2pr resume <TICKET>` re-enters the same state:
`DriverUnavailableError` (CLI missing, unknown driver), `ExecutionConfigError` (no model for a role, unknown endpoint), a
failed supervisor run (not the worker's fault), action failures in `submit`, and missing plan files or dependency
errors.

### Worked example: how the budgets interact

Canonical settings: `max_total_iterations: {base: 10, per_task: 2}`, `budgets: implement-cycle: 5`, `implement`
`max_attempts: 4`, and `jira-ingest` `max_attempts: 2`. The cap is checked before every state visit. A visit is
blocked once `total_iterations` has reached the cap.

**Cap for this plan:** the planner writes 3 tasks: `T1` (implement `a.py`), `T2` (implement `b.py`), and `T3` (test
`test_a.py`). N = 3, so the cap is 10 + 2 × 3 = **16**.

**Run A: a few recoverable failures, then success (plan mode, the default)**

| Visit | State | What happens | Counter changes | Total |
|---|---|---|---|---|
| 1 | jira-ingest | Succeeds | — | 1 |
| 2 | plan | Succeeds | — | 2 |
| 3 | implement | The coder run fails (`llm-error`) and routes back to `implement`. | `implement` = 1 | 3 |
| 4 | implement | Retry with the feedback; the coder edits `a.py`, `b.py` and `test_a.py`. | — | 4 |
| 5 | run-tests | Tests fail and route to `implement` | `implement-cycle` = 1 | 5 |
| 6 | implement | Fix pass from the test output | — | 6 |
| 7 | run-tests | Pass | — | 7 |
| 8 | review | `changes_requested` naming `a.py` and routes to `implement` | `implement-cycle` = 2 | 8 |
| 9 | implement | One coder pass over the plan with the `a.py` finding in the brief | — | 9 |
| 10 | run-tests | Pass | — | 10 |
| 11 | review | `approve` | — | 11 |
| 12 | submit | `pr-description.md` valid, actions succeed, then `done` | — | 12 |

The run completes with 12 of 16 visits used and 2 of 5 shared cycles used. Each failure costs one visit, and that
visit counts toward the cap as well as toward its own counter. The `preflight` visit runs before visit 1 and is not counted in this table.

In task mode, visit 3 would instead fail at the task whose coder run errored (for example `llm-error` on `test_a.py`), increment `implement:T3`,
and visit 4 would resume at `T3` with `T1` and `T2` kept. Visit 9 would re-run only `T1`, the task that owns `a.py`.

**Run B: `jira-ingest` returns invalid output twice**

1. Visit 1: `requirements.md` lacks `## Requirements`. The outcome is `invalid_output`, which has no transition of its
   own here and falls back to the `failure` self-loop, so `jira-ingest` = 1 (limit 2) and the run retries.
2. Visit 2: invalid output again. `jira-ingest` = 2 reaches the limit, so the run escalates to `human-review`.

Two visits are used and the run escalates.

**Run C: the cap binds before the shared budget**

Without failures, the run takes 6 visits (jira-ingest, plan, implement, run-tests, review, submit). Each
`implement → run-tests → review` cycle costs 3 more visits. With a cap of 16, the first pass uses 5 visits, and three
full cycles bring the total to 14. The fourth cycle then starts, and the cap stops the run after two of its visits.
The run escalates with 4 of the 5 `implement-cycle` units used.

So with a 3-task plan, the cap, not `implement-cycle`, is the limit that matters. A larger plan raises the cap by 2
per task, which lets more cycles run.

| Knob | Counts | When it's exhausted |
|---|---|---|
| `retry.max_total_iterations` (`base`, `per_task`) | Every state visit | Escalates before the next visit once `total_iterations` ≥ base + per_task × N |
| `budgets.implement-cycle` | `run-tests` failures and `review` `changes_requested` | The failure that reaches 5 escalates |
| `implement` `max_attempts: 4` | Plan mode: every coder failure (`implement`). Task mode: each task's failures (`implement:<task>`) plus fix-pass failures (`implement`) | The 4th failure on the same counter escalates |
| `jira-ingest` `max_attempts: 2` | Invalid or rejected `jira-ingest` output | The 2nd failure escalates |

## Step protocol (`next` / `record`)

IDE orchestrators (Steps mode) drive the same state machine one step at a time. Validation, evaluation, transitions,
budgets, and persistence stay in the executor, so both ways behave identically.

`jira2pr next <TICKET> [--workflow W]` (`--workflow` creates the state for a new ticket) prints one JSON action:

| `action` | Meaning | Extra fields |
|----------|---------|--------------|
| `invoke` | run the sub-agent `agent` with `message` verbatim, then `record` | `agent`, `model`, `instructions`, `message`, `output_file`, `write_scope`, `tools` |
| `evaluate` | run the `supervisor` with `message`, save its JSON reply to `decision_file`, then `record` | the same, plus `decision_file` |
| `record` | no agent needed (verification state); call `record` | — |
| `done` | terminal state reached | `status` |
| `error` | `next` failed | `error` |

Every action also carries `ticket`, `state`, `attempt`, and `record` (the command to run next). The `message` is
exactly what the driver would have sent: `next` runs the normal worker path with a `_CaptureBackend`, which records the
first `AgentInvocation` instead of running it. The step always uses plan mode, because external harnesses edit many
files in one session.

`next` stores the step in `state.metadata.pending_step` (`state`, `attempt`, `phase`). Calling `next` again before
`record` returns the same step without counting a new visit. For the coder, `next` also stores a fingerprint of the
working tree (changed files and the plan files), and the implementation baseline is written at that point.

`jira2pr record <TICKET> [--supervisor external|driver] [--driver D]`:

1. **Worker phase.** Validates what the external agent left on disk. Artifact states run `finalize_artifact()`. The
   coder step records the changes outside the plan (`check_scope()`, no failure) and fails with `empty-diff` only if the
   fingerprint is unchanged since `next`.
2. **Supervised states.** With `--supervisor external` (default), the step moves to an `evaluate` phase and `record`
   returns `outcome: pending-evaluation`; the next `next` returns the `evaluate` action. With `--supervisor driver`, the
   supervisor runs through the configured driver inside `record`.
3. **Transition.** Applies the outcome exactly like `step()` (feedback, findings, actions, history, counters) and
   clears `pending_step`. It prints `outcome`, `reason`, `feedback`, and `next_state`.

Unlike `jira2pr run`, an external agent's changes outside the plan are recorded, not reverted, and protected paths are
reverted by `record`. Nothing outside the plan fails the step.

## State file

`.jira2pr/state/<TICKET>.yaml` is written atomically **only** by the executor. Fields
include `workflow`, `work_item`, `status` (`active|completed|escalated|failed`), `current_state`,
`retry_counts` (keyed by state, budget, or `<state>:<task>`), `total_iterations`, `artifacts`, `decisions`,
`escalations`, `history`, `open_findings`, and `metadata` (for example `pr_number` after `pr.create`, and
`pending_step` while a Steps-mode step is in progress). `jira2pr resume <TICKET>` simply reloads it and re-enters
`run()`. Ticket keys are validated (`^[A-Z][A-Z0-9]*-[0-9]+$`) before being used in a path.

## Plan approval

A state with `approval: true` (`plan` in the `feature` workflow) pauses the run after it succeeds. The executor sets
`status: awaiting_approval`, records the artifact's SHA-256 under `metadata.approval`, and stops; `run`/`resume` exit
with code 3, and `next` returns `{"action": "await_approval", ...}`.

Whether the pause applies comes from `requirements.md` (`Plan Approval Required: Yes|No|Unspecified` in Ticket Metadata,
or the ticket's own "Plan approval required: ..." line), parsed deterministically in `runtime/workflow/approval.py`. It
fails safe: approval is required unless the document says "No" and never "Yes". A missing field, a placeholder or
`Unspecified` all require approval.

- `jira2pr approve <TICKET>` records the approval; `jira2pr resume <TICKET>` (or `next`) continues.
- `jira2pr approve <TICKET> --reject --feedback "..."` writes the feedback for the gated state and re-enters it. The
  planner reads it like any retry feedback. Human rejections do not consume the retry budget.
- A human approval covers that exact `plan.yaml`. If the file changes later, approval is requested again.
- `--auto-approve` (on `run`, `resume`, `record`) skips the pause for unattended runs and records `mode: auto`.

---

# Platform Support

Platforms are install shells only. Every shell emits the same `.jira2pr/` payload, the same Python executor runs every
workflow, and every shell supports headless runs and Steps mode. Shells differ in the IDE files they add and in the
default driver written to `execution.yaml`.

## Summary

| Concern | `runtime` (headless) | `copilot` | `claude` |
|---------|----------------------|-----------|----------|
| CLI target | `jira2pr init --platform runtime` (default) | `jira2pr init --platform copilot` | `jira2pr init --platform claude` |
| Who drives the workflow? | `WorkflowExecutor` (Python) | `WorkflowExecutor`; the `orchestrator` agent delegates or relays steps | `WorkflowExecutor`; the `orchestrator` sub-agent delegates or relays steps |
| Default driver | `copilot-cli` | `copilot-cli` | `claude-code` |
| Headless entry point | `jira2pr run` / `resume` / `status` | `/feature` prompt (Delegate) or `jira2pr run` | `/feature` command (Delegate) or `jira2pr run` |
| Steps mode | `jira2pr next` / `record` from any harness | `/feature-steps` prompt | `/feature-steps` command |
| Shell emitted | `AGENTS.md`, `.jira2pr/README.md` | `.github/agents/*.agent.md`, `.github/prompts/*.prompt.md`, `.github/instructions/*.instructions.md`, `.github/copilot-instructions.md`, `.github/README.md` | `.claude/agents/*.md`, `.claude/commands/*.md`, `CLAUDE.md`, `.claude/JIRA2PR-README.md` |
| Frontmatter models | none | `platform-extras/copilot/models.yaml` | `platform-extras/claude/models.yaml` |
| Driver models | `.jira2pr/config/execution.yaml` | `.jira2pr/config/execution.yaml` | `.jira2pr/config/execution.yaml` |
| Shared payload | `.jira2pr/` | `.jira2pr/` | `.jira2pr/` |

OpenCode is not supported: its adapter predates the workflow DSL and stays quarantined in
`platforms/_opencode_quarantined.py`. `--platform opencode` is rejected.

## Runtime (headless)

`RuntimeAssembler` emits **data only**: the core payload, `AGENTS.md` (from `canonical/project-instructions.md`, with an
agent table that omits the orchestrator and lists `copilot-cli` models), `.jira2pr/README.md`, and `.env.example`. No
workflow Python is generated into the target repo; the installed `jira2pr` package owns behavior, so generated files
cannot drift from the engine.

Use it for CI or terminal-only use: `jira2pr run feature <TICKET>`. Change `default_driver` or per-role settings in
`.jira2pr/config/execution.yaml` to use Claude Code or local models.

## GitHub Copilot

`CopilotAssembler` emits an IDE shell under `.github/`:

```text
.github/
├── agents/<slug>.agent.md              # frontmatter (description, name, tools, model, agents) + role body
├── prompts/
│   ├── <workflow>.prompt.md            # Delegate mode: `jira2pr run <workflow> <TICKET>`
│   ├── <workflow>-steps.prompt.md      # Steps mode: next → sub-agent → record
│   ├── resume.prompt.md
│   └── status.prompt.md
├── instructions/
│   ├── workflow-protocol.instructions.md       # criteria, retry/escalation policy, supervisor schema
│   ├── capabilities.instructions.md            # capability → script / native tool table
│   └── artifact-schemas.instructions.md        # index of .jira2pr/artifacts/*
├── copilot-instructions.md             # project instructions (from canonical/project-instructions.md)
└── README.md
```

Mapping rules:

- Only the `orchestrator` is `user-invocable: true`; all others are sub-agents only.
- `tools`: every agent gets `read`/`edit`; workers and the orchestrator get `execute` (workers run
  `jira2pr validate-artifact` and tests; the orchestrator runs `jira2pr run|next|record`); script-bound capabilities or
  declared `actions` add `execute`; native capabilities add the matching tool (`web.search` → `fetch`, `diff.read` /
  `test.results` → `search`); `can_delegate` adds `agent`; the orchestrator also gets `agent` and `plan`; the supervisor
  loses `edit`. The `agents:` frontmatter list is `can_delegate`.
- `model:` comes from `platform-extras/copilot/models.yaml` (interactive sessions only).
- Role bodies come from `render_role_body()`, the same text as `.jira2pr/agents/<slug>.md`.
- Headless runs from this shell use the `copilot-cli` driver by default.

## Claude Code

`ClaudeAssembler` emits:

```text
.claude/
├── agents/<slug>.md          # frontmatter (name, description, tools, model) + role body
├── commands/
│   ├── <workflow>.md         # Delegate mode: `jira2pr run <workflow> $ARGUMENTS`
│   ├── <workflow>-steps.md   # Steps mode with the Task tool
│   ├── resume.md
│   └── status.md
└── JIRA2PR-README.md
CLAUDE.md                     # project instructions with the agent table
```

`tools` frontmatter: `Read, Grep, Glob` for every agent; non-supervisor agents add `Edit, Write, Bash`; `web.search`
adds `WebFetch, WebSearch`; the orchestrator adds `Task`. `model:` comes from `platform-extras/claude/models.yaml`.
Headless runs use the `claude-code` driver by default.

## Mixing drivers and models

The shell sets only `default_driver`. Any role can run on another driver, model, or endpoint through `roles` and
`endpoints` in `.jira2pr/config/execution.yaml` (see [Platform-Specific Configuration](#platform-specific-configuration)).
For example, a Copilot-shell project can run the coder on a local Ollama model through `copilot-cli` and the reviewer
on `claude-code`. Git and pull-request actions never depend on the driver: the executor runs them.

## Adding a platform or driver

**Install shell:**

1. Create `canonical/platform-extras/<platform>/` with `README.md.tpl` and, for an IDE shell, `models.yaml`.
2. Add `engine/compiler/assembler/platforms/<platform>.py` with a `PlatformAssembler` subclass
   (`name = "<platform>"`, `default_driver = "<driver>"`) whose `assemble()` calls `assemble_core()` and then emits
   only the shell files.
3. Register it in `platforms/__init__.py::_get_platforms()`.
4. Add tests in `engine/tests/test_<platform>_assembler.py`.

**Driver:**

1. Add a `Driver` subclass in `engine/runtime/drivers/` that implements `build_command()` (map the tool vocabulary
   and always-denied git commands to CLI permissions; map endpoints to environment variables) and `parse_output()`.
2. Register it in `runtime/drivers/__init__.py::DRIVERS`, add it to `DRIVER_CHOICES` in the CLI and `KNOWN_DRIVERS` in
   the compiler validator, and add its model map to `canonical/execution.yaml`.
3. Add tests in `engine/tests/test_drivers.py`.

Canonical files must stay platform-agnostic: never add platform names, tool names, or model IDs to
`canonical/agents|workflows|artifacts`.

---

# Workflow DSL Reference

A `canonical/workflows/<name>.workflow.yaml` file is a state machine:

```yaml
version: 1
workflow: feature
initial_state: preflight
retry:
  max_total_iterations:           # optional; integer, or {base, per_task} to scale with plan size
    base: 10
    per_task: 2
budgets:
  implement-cycle: 5              # shared by every state that sets retry.budget
states:
  preflight:
    kind: preflight               # deterministic test run on the unmodified repository; no worker
    transitions:
      success: jira-ingest
      failure: human-review
      escalate: human-review      # a failing test run escalates at once
  plan:
    worker: planner               # slug from workflows/shared/workers.yaml
    consumes: [requirements.md, decisions/*.md]   # inputs (globs allowed)
    produces: [plan.yaml]         # empty/absent → repository-editing worker
    approval: true                # pause for human approval after success (see "Plan approval")
    updates: [workflow-state.md]
    validation:
      success_criteria: planning  # key in workflows/shared/success-criteria.yaml
    retry:
      max_attempts: 3
    transitions:
      success: implement
      failure: plan               # self-loop = bounded retry
      escalate: human-review
  implement:
    worker: coder
    consumes: [plan.yaml, decisions/*.md, review.md]  # review.md exists only after a review
    updates: [workflow-state.md]
    validation:
      supervisor: false           # success is final; the next state judges it
    retry:
      max_attempts: 4
    transitions:
      success: run-tests
      failure: implement          # self-loop = bounded retry
      escalate: human-review
  run-tests:
    kind: verification            # deterministic scope + test + lint; no worker
    retry:
      budget: implement-cycle     # draws from the shared budget (cycle edge)
    transitions:
      success: review
      failure: implement          # feedback is handed to implement
      escalate: human-review
  submit:
    worker: pr-author
    produces: [pr-description.md]
    validation:
      supervisor: false           # deterministic validation + actions decide success
    transitions:
      success: done
      failure: submit
      escalate: human-review
  done:
    terminal: true
    outcome: success              # success | escalated
```

Fields: `kind` is `worker` (default) or `verification`. A verification state declares no `worker`.
`approval: true` is allowed only on a worker state that produces an artifact. A rejection re-enters that state.
`validation.supervisor: false` skips the supervisor for a worker state. The `reviewer` state is always judged by its
verdict block, not by the supervisor. `retry.max_attempts` and `retry.budget` determine whether a cross-state failure
consumes a counter (see "Counting retry attempts"). `transitions.invalid_output` routes unusable worker output (any
artifact that fails deterministic validation, for example a malformed `review.md`) and falls back to `failure` when unset.

Rules enforced by `validate()` at compile time: every `worker` exists in `workers.yaml`; every
transition target is a defined state; every `success_criteria` key exists; capabilities referenced by
workers exist with the right `type` (`runtime_context` → `context`, `actions` → `action`);
`can_delegate` targets are real agents; artifact schemas exist; every state is reachable; every role has a model on
each known driver in `execution.yaml`; `implement_strategy` is `plan` or `task`; and an IDE shell's `models.yaml` has
a model for every agent.

Success criteria (`success-criteria.yaml`) are labels, e.g. `planning: [requirements_covered,
implementation_feasible, test_strategy_defined]`. With `criteria_evaluation.mode: all_pass`, any
unverified label becomes a `violation`; the supervisor returns `failure` if the worker can fix it, or
`escalate` if a human decision is needed (escalation takes precedence).

---

# Runtime Files Written per Ticket

All under `.jira2pr/` and never tracked in `.manifest.json`:

```text
state/<TICKET>.yaml                          # WorkflowState (executor-only writer);
                                             # metadata.pending_step while a Steps-mode step is open
state/archive/<TICKET>.yaml                  # archived state
artifacts/<TICKET>/requirements.md|plan.yaml|review.md|pr-description.md
context/<TICKET>/jira-read context, git-status context
context/<TICKET>/repository-map.txt          # git ls-files file inventory (planner)
context/<TICKET>/implement-baseline.json     # dirty files + plan-target digests at the first implement visit
context/<TICKET>/coder-task-<id>.yaml        # task mode only: per-task context
context/<TICKET>/deviations.json            # unplanned files kept for review (lockfiles, extras)
context/<TICKET>/unplanned-changes.md        # evidence: unplanned files with diffs, and plan tasks left unchanged
context/<TICKET>/implementation-diff.patch   # evidence: diff of plan files and kept extras (no lockfiles)
context/<TICKET>/test-results.txt            # evidence: includes `exit_code:`
context/<TICKET>/preflight-test-results.txt  # the test run on the unmodified repository, before any agent
context/<TICKET>/lint-results.txt
context/<TICKET>/supervisor-<state>-decision.json
context/<TICKET>/<state>-feedback.json       # WorkerFeedback, addressed to the state that acts on it
                                             # (e.g. implement-feedback.json after a failed run-tests)
context/<TICKET>/<state>-findings.json       # open review findings; archive/<state>-findings-<n>.json per cycle
context/<TICKET>/commit-files.txt            # commit manifest: plan files plus kept deviations
logs/jira2pr.log                             # all levels; console shows INFO (DEBUG with --debug)
logs/agents/<timestamp>-<role>-<driver>.log  # driver transcript: argv, exit, duration, message, stdout, stderr
```

`jira2pr clear-cache <TICKET>` removes a ticket's cached artifacts, context, and state. Prefer it to
deleting files by hand.

---

# Safety Boundaries

- **Ticket keys** are validated (`^[A-Z][A-Z0-9]*-[0-9]+$`) before being joined into any path.
- **Plan paths** must resolve inside the repository root. The coder may write any file inside the repository, and
  nothing outside it. Changes outside the plan are recorded for the reviewer, not refused; protected paths and symlinks
  that point outside the repository are reverted (`capture_scope` / `revert_out_of_scope`). Artifact workers may write
  only their artifact.
- **Agent permissions** are granted per role through the driver's tool vocabulary. Shell access is limited to the command
  prefixes the role needs (Copilot CLI scopes writes to the repository with `write(<repo>/**)`), and `git push|commit|reset|checkout|rebase` and `gh` are always denied.
- **Commits** stage only files derived from `plan.yaml` (a manifest); `git.py commit` aborts if the
  index holds anything not in the manifest. Only the executor runs git and PR actions.
- **Capability params** are validated against the DSL's argument template; unknown params and missing
  placeholders raise `CapabilityError`, so no arbitrary arguments reach a script.
- **Workers cannot mutate workflow state or choose transitions**; only the executor does.
- **Bounded loops**: per-state `max_attempts`, shared `budgets` (for example `implement-cycle` across run-tests and review),
  global `max_total_iterations`, one fix attempt per verification failure, one corrective re-ask for supervisor JSON,
  a driver timeout per role (`timeout_seconds`, default 1800s), and bounded evidence output
  (`MAX_FAILURE_OUTPUT_CHARS`, 600s command timeout).
- **Secrets** live in `.env` (never committed); `.env.example` is the template.

---

# Testing

```bash
make test          # python3 -m pytest tests/ -q (from engine/); pytest/ruff are in the dev dependency group
make lint          # ruff check engine/
```

| Test file | Covers |
|-----------|--------|
| `test_registry.py`, `test_workflow_loader.py`, `test_validator.py` | canonical loading and cross-reference validation, driver and frontmatter models |
| `test_runtime_assembler.py`, `test_copilot_assembler.py`, `test_claude_assembler.py`, `test_writer.py` | generated output for each install shell, idempotency (`check` mode), manifest pruning |
| `test_drivers.py` | driver command lines, permissions, endpoints, output parsing, `ExecutionConfig`, `DriverBackend` prompts and JSON re-ask |
| `test_transitions.py`, `test_state_manager.py` | pure transition/retry logic; atomic state persistence |
| `test_executor_mock.py` | full workflow via `MockBackend` (happy path, both implement strategies, verification loop and budget exhaustion, review routing to implement, global cap, resume, `next`/`record`) with `subprocess.run` patched |
| `test_artifact_validation.py`, `test_verification.py`, `test_task_scope.py` | normalizer and validator rules, baseline and scope checks, revert of out-of-scope edits |
| `test_review_findings.py`, `test_findings_status.py`, `test_worker_task_context.py`, `test_lint_autofix.py`, `test_repository_context.py` | review findings lifecycle, task-mode context, lint-fix evidence, planner inventory |
| `test_action_executor.py`, `test_capabilities.py` | commit/push/PR actions, capability → argv resolution |
| `test_integrations_*.py` | `jira.py`, `git.py`, `github.py` helper scripts |

Tests load `canonical/` from the repo root (`conftest.py` also puts `engine/` and `engine/compiler/` on
`sys.path`). To run a workflow without any agent CLI, use `jira2pr run feature <T> --driver mock`.

---

# Troubleshooting

| Symptom | Likely cause / action |
|---------|-----------------------|
| `execution.yaml: drivers.<driver>.models.<slug>: no model configured` on `init` | add the role to `canonical/execution.yaml` for every driver |
| `ERROR: models.<slug>: no model configured` on `init` | add the agent to `platform-extras/<platform>/models.yaml` (IDE shells) |
| `Execution configuration not found: .jira2pr/config/execution.yaml` | the package predates the driver layer; re-run `jira2pr init` |
| `Driver '<name>' requires '<cli>' on PATH` | install and authenticate the Copilot CLI (`copilot`) or Claude Code (`claude`), or select another driver with `--driver` or `roles` |
| `No model configured for role '<role>' on driver '<driver>'` | set `drivers.<driver>.models.<role>` or `roles.<role>.model` in `.jira2pr/config/execution.yaml` |
| Workflow ends `escalated` | read `state/<TICKET>.yaml` → `escalations` and `retry_counts`, and `context/<TICKET>/*-feedback.json`. The counter that ran out tells you why: `implement-cycle` means five `run-tests` failures or review change requests; `implement` or `implement:<task>` means four coder failures; `review` means three malformed `review.md`; `submit` means an invalid `pr-description.md`. Fix, then `jira2pr resume <TICKET>` |
| Plan rejected: `create target already exists` / `modify target does not exist` | the planner's file paths disagree with the repo; feedback is passed to the retry automatically |
| `implement` `llm-error`, `empty-diff`, `verification` | see `implement-feedback.json`; run `jira2pr verify-implementation <TICKET> --scope-only` to list the unplanned changes and unchanged plan tasks | |
| `run-tests` fails with `No test command configured` | set `verification.test_command` / `lint_command` in `.jira2pr/config/execution.yaml` |
| Steps mode: `No step in progress` from `record` | run `jira2pr next <TICKET>` first |
| Need details | rerun with `jira2pr --debug ...`; see `.jira2pr/logs/jira2pr.log` and the driver transcripts in `.jira2pr/logs/agents/` |

---

# Command Reference

```bash
# from a source checkout (engine/)
cd engine && pip install -e .

jira2pr init   --platform runtime|copilot|claude --target-dir <project>   # generate package
jira2pr check  --platform runtime|copilot|claude --target-dir <project>   # CI: exit 1 if stale
jira2pr run    feature PROJ-123 [--driver copilot-cli|claude-code|mock]
jira2pr resume PROJ-123 [--driver copilot-cli|claude-code|mock]
jira2pr approve PROJ-123 [--reject --feedback "..."]                # plan approval; then `resume`
jira2pr status PROJ-123
jira2pr list
jira2pr clear-cache PROJ-123                                        # remove cached artifacts/state

# step protocol (IDE orchestrators, Steps mode); JSON on stdout
jira2pr next   PROJ-123 [--workflow feature]
jira2pr record PROJ-123 [--supervisor external|driver] [--driver copilot-cli|claude-code|mock] [--auto-approve]

# deterministic checks (used by agents and orchestrators)
jira2pr validate-artifact <path> [--fix] [--implemented] [--repo-root <dir>]
jira2pr verify-implementation [PROJ-123] [--scope-only]

jira2pr --debug <command> ...                                       # debug logging

make test      # cd engine && python3 -m pytest tests/ -q
make lint      # ruff check (FIX=1 to autofix)
```

The package depends only on `PyYAML`. Required environment (`.env` in the target repo): `JIRA_BASE_URL`, `JIRA_EMAIL`,
`JIRA_API_TOKEN`, and `GITHUB_TOKEN` (or `BITBUCKET_TOKEN` + `BITBUCKET_USERNAME`). The selected agent CLIs (`copilot`,
`claude`) must be installed and authenticated, and any endpoint in `execution.yaml` (for example a local Ollama server)
must be reachable.

---

# Rules for Coding Agents Working in This Repo

1. **Edit `canonical/` and `engine/`, never generated output** (`.jira2pr/`, `.github/`, `.claude/`, `AGENTS.md`,
   `CLAUDE.md`, `tmp/`, `examples-autogenerated/`). Regenerate with `jira2pr init`.
2. Canonical semantics stay platform-neutral; platform specifics go in `platform-extras/`, an install shell, or a driver.
3. Workers never change workflow state or choose transitions; the supervisor never chooses the next
   state; only the executor applies workflow-defined transitions.
4. Cross-references (worker slugs, transition targets, success-criteria keys, capability IDs, models)
   are enforced by `engine/compiler/assembler/validator.py`. When adding any of these, update the
   validator tests in `engine/tests/`.
5. Keep deterministic work (tests, lint, git, JIRA, PR creation, schema validation, scope checks) in executor code,
   not in LLM prompts.
6. Run `make test` and `make lint` before finishing. Lint may report pre-existing import-order findings
   in files you did not touch; do not fix unrelated ones.

---

# Current Implementation Status and Known Gaps

Verified against the repository state at the time of writing; reconcile before relying on any item.

| Area | Status |
|------|--------|
| Python executor, `feature` workflow, `run`/`resume` and `next`/`record` | Implemented end to end and exercised with `MockBackend` |
| Drivers (`copilot-cli`, `claude-code`) | Command construction, permissions, endpoints, and output parsing are unit-tested. They are not yet exercised against the live CLIs in CI |
| Structured output | `claude-code` passes `--json-schema`. The Copilot CLI has no schema-enforced output, so the executor parses JSON from the reply and re-asks once; a second invalid reply is treated as supervisor `failure` |
| Install shells (`runtime`, `copilot`, `claude`) | `jira2pr init` works for all three. The Copilot and Claude Code shells have not been exercised in a live IDE session |
| `bugfix` and `scope-creep` workflows | Files are empty; the compiler and loader skip them with a warning |
| OpenCode | Not supported; quarantined in `_opencode_quarantined.py` |
| Test suite | `make test` (from the repo root). 302 pass at the time of writing. `MockBackend` implements every `AgentBackend` mode by output file name, and executor tests patch `subprocess.run` |
| Context strategy | Implemented in `runtime/workflow/context_strategy.py`: file inventory via `git ls-files` for the planner, evidence files for the reviewer; agents explore file contents themselves |
| Dependencies | The package depends only on `PyYAML` |

Suggested next steps, in order: (1) add a CI smoke test that runs each driver against its live CLI; (2) author
`bugfix` and `scope-creep` workflows or remove the placeholders; (3) exercise the Copilot and Claude Code shells in live
IDE sessions in both Delegate and Steps modes.

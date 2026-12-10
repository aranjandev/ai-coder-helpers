"""Invoke worker agents for individual workflow states.

Worker execution is file-oriented, and every worker runs through an
``AgentBackend`` (agent-CLI drivers in production, ``MockBackend`` in tests).

Required context is assembled from:
- the worker's agent definition
- its artifact schema, when applicable
- artifacts declared by the workflow state's ``consumes`` field
- runtime context capabilities materialized as files
- optional repository context selected by ``ContextStrategy``

Artifact-producing workers write directly to the artifact declared by the
workflow state. Non-artifact workers, such as the coder, modify repository
state instead.

Runtime context capabilities such as ``jira.read`` and ``git.status`` are
resolved deterministically before worker invocation and materialized under
``.jira2pr/context/<TICKET-KEY>/``.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from compiler.assembler.model import (
    AgentSpec,
    StateSpec,
    WorkflowSpec,
)
from runtime.artifacts.normalizer import (
    normalize_artifact,
)
from runtime.artifacts.validator import (
    ArtifactValidationError,
    parse_pr_actions,
    validate_artifact,
)
from runtime.backends.base import AgentBackend
from runtime.capabilities import (
    CapabilityError,
    resolve,
)
from runtime.drivers.base import SHELL_GIT_READ, WEB_FETCH, AgentInvocationError
from runtime.logging_config import get_logger
from runtime.workflow.context_strategy import (
    ContextStrategy,
)
from runtime.workflow.deviations import (
    IGNORED_PREFIXES,
    ScopeDecision,
    active_deviations,
    settle_scope,
)
from runtime.workflow.feedback import (
    FINDING_ADDRESSED,
    OPEN_FINDING_STATUSES,
    WorkerOutputError,
    feedback_path,
    open_findings,
    read_findings,
    set_finding_status,
)
from runtime.workflow.loader import (
    RuntimeProject,
)
from runtime.workflow.task_scope import (
    ScopeSnapshot,
    capture_scope,
    find_out_of_scope,
    revert_out_of_scope,
)
from runtime.workflow.verification import (
    ensure_baseline,
    load_plan_entries,
    unchanged_plan_tasks,
)

logger = get_logger("workflow.worker_invoker")

# Runtime-context capabilities that agent-CLI roles fulfil with their own tools.
CAPABILITY_TOOLS: dict[str, str] = {
    "web.search": WEB_FETCH,
    "diff.read": SHELL_GIT_READ,
    "git.status": SHELL_GIT_READ,
}


@dataclass(frozen=True)
class RepositoryTask:
    id: str
    kind: str # "implementation" or "test"
    file_path: str
    edit_mode: str
    instructions: str
    dependencies: tuple[str, ...]
    verifies: tuple[str, ...] = ()
   
def _fetch_runtime_context(
    project: RuntimeProject,
    worker_slug: str,
    ticket_key: str,
) -> list[Path]:
    """Resolve script-backed runtime context into read-only context files.

    Context capabilities such as ``jira.read`` and ``git.status`` are
    deterministic integrations executed before the worker is invoked.

    Their stdout is materialized under:

        .jira2pr/context/<TICKET-KEY>/

    The returned paths are then supplied to the worker as read-only context.

    Native capabilities are skipped here because they are fulfilled directly
    by the execution platform.

    Returns:
        Paths to context files produced by script-backed context capabilities.
    """
    worker = project.workers.get(worker_slug)
    if not worker or not worker.runtime_context:
        logger.debug(
            f"Worker '{worker_slug}' has no runtime context capabilities"
        )
        return []

    repo_root = project.core_dir.parent

    context_dir = project.context_dir(ticket_key)
    context_dir.mkdir(parents=True, exist_ok=True)

    context_files: list[Path] = []

    for cap_id in worker.runtime_context:
        cap = project.capabilities.get(cap_id)

        if cap is None:
            logger.warning(
                f"Capability '{cap_id}' not found in project.capabilities"
            )
            continue

        # Native capabilities are provided by the platform itself.
        if cap.binding.kind != "script":
            logger.debug(
                f"Skipping native context capability '{cap_id}'"
            )
            continue

        # This function only materializes context capabilities.
        if cap.type != "context":
            logger.debug(
                f"Skipping non-context capability '{cap_id}'"
            )
            continue

        params: dict[str, str] = {}

        if cap_id == "jira.read":
            params["ticket_key_or_url"] = ticket_key

        logger.info(f"Resolving runtime context: {cap_id}")

        try:
            argv = resolve(
                cap,
                str(repo_root),
                params,
            )

            logger.debug(f"Running: {' '.join(argv)}")

            result = subprocess.run(
                argv,
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )

        except CapabilityError as exc:
            logger.error(
                f"Failed to resolve capability '{cap_id}': {exc}"
            )
            raise RuntimeError(
                f"Failed to resolve capability '{cap_id}': {exc}"
            ) from exc

        except subprocess.TimeoutExpired as exc:
            logger.error(
                f"Context capability '{cap_id}' timed out after 60s"
            )
            raise RuntimeError(
                f"Capability '{cap_id}' timed out"
            ) from exc

        if result.returncode != 0:
            error = result.stderr.strip()

            logger.error(
                f"Context capability '{cap_id}' failed: {error}"
            )

            raise RuntimeError(
                f"Capability '{cap_id}' exited "
                f"{result.returncode}: {error}"
            )

        # Convert a capability identifier into a stable filename.
        #
        # jira.read  -> jira-read.json
        # git.status -> git-status.txt
        filename = _context_filename(cap_id)

        context_path = context_dir / filename
        context_path.write_text(result.stdout)

        context_files.append(context_path)

        logger.info(
            f"Context '{cap_id}' materialized at {context_path}"
        )

    return context_files


def _context_filename(cap_id: str) -> str:
    """Return the runtime context filename for a capability."""

    names = {
        "jira.read": "jira-ticket.json",
        "git.status": "git-status.txt",
    }

    return names.get(
        cap_id,
        f"{cap_id.replace('.', '-')}.txt",
    )


def _require_worker_slug(
    state: StateSpec,
) -> str:
    """Return the state's worker slug or raise for an invalid state."""

    if state.worker is None:
        raise ValueError(
            f"State '{state.name}' has no worker to invoke"
        )

    return state.worker


def _require_agent(
    project: RuntimeProject,
    worker_slug: str,
) -> AgentSpec:
    """Return the worker's agent definition or raise if it is unknown."""

    agent = project.agent(worker_slug)

    if agent is None:
        raise ValueError(
            f"Unknown worker agent '{worker_slug}'"
        )

    return agent


def _build_worker_context(
    *,
    project: RuntimeProject,
    state: StateSpec,
    agent: AgentSpec,
    worker_slug: str,
    ticket_key: str,
    artifacts_dir: Path,
    context_strategy: ContextStrategy,
) -> list:
    """Build the read-only context supplied to a worker.
    Required runtime capabilities are materialized first. ContextStrategy then
    combines agent instructions, artifact schemas, consumed artifacts, runtime
    context files, and optional execution context.
    """

    runtime_context_files = _fetch_runtime_context(
        project,
        worker_slug,
        ticket_key,
    )

    logger.debug(
        "Resolved %d runtime context file(s) for '%s'",
        len(runtime_context_files),
        worker_slug,
    )

    read_files = context_strategy.build_read_files(
        project=project,
        state=state,
        agent=agent,
        ticket_key=ticket_key,
        artifacts_dir=artifacts_dir,
        runtime_context_files=runtime_context_files,
    )

    logger.info(
        "Worker '%s' context contains %d read-only file(s)",
        worker_slug,
        len(read_files),
    )

    logger.debug(
        "Read-only context files for '%s':\n%s",
        worker_slug,
        "\n".join(
            f"  - {path}"
            for path in read_files
        ),
    )

    return read_files


def _require_single_output(
    state: StateSpec,
) -> str:
    """Return the single artifact declared by an artifact-producing state."""

    if len(state.produces) != 1:
        raise ValueError(
            f"State '{state.name}' produces "
            f"{len(state.produces)} artifacts. "
            "Artifact workers currently require exactly one "
            "primary artifact per invocation."
        )

    return state.produces[0]

def _extra_tools(worker) -> frozenset[str]:
    """Return the agent-CLI tools a worker's capabilities need."""

    if worker is None:
        return frozenset()
    return frozenset(
        CAPABILITY_TOOLS[cap_id]
        for cap_id in worker.runtime_context
        if cap_id in CAPABILITY_TOOLS
    )


def _invoke_artifact_worker(
    project: RuntimeProject,
    workflow: WorkflowSpec,
    state: StateSpec,
    worker_slug: str,
    worker,
    read_files: list[Path],
    artifacts_dir: Path,
    repo_root: Path,
    backend: AgentBackend,
) -> tuple[dict[str, str], dict[str, str]]:
    """Execute an artifact-producing worker."""

    output_name = _require_single_output(state)
    output_path = artifacts_dir / output_name
    output_path.parent.mkdir(parents=True, exist_ok=True)

    logger.info(
        "Worker '%s' will produce artifact: %s",
        worker_slug,
        output_path,
    )

    scope = capture_scope(repo_root)
    try:
        backend.produce_artifact(
            role=worker_slug,
            instructions=project.agent_path(worker_slug),
            read_files=read_files,
            output_file=output_path,
            repo_root=repo_root,
            extra_tools=_extra_tools(worker),
        )
    except AgentInvocationError as exc:
        revert_out_of_scope(scope, allowed={output_path})
        raise WorkerOutputError(
            source="llm-error",
            reason=f"Worker '{worker_slug}' run failed: {exc}",
        ) from exc
    except Exception:
        revert_out_of_scope(scope, allowed={output_path})
        logger.exception("Artifact worker '%s' failed", worker_slug)
        raise

    reverted = revert_out_of_scope(scope, allowed={output_path})
    if reverted:
        logger.warning(
            "Worker '%s' changed files besides its artifact; reverted: %s",
            worker_slug,
            ", ".join(reverted),
        )

    return finalize_artifact(
        worker_slug=worker_slug,
        output_path=output_path,
        repo_root=repo_root,
    )


def finalize_artifact(
    *,
    worker_slug: str,
    output_path: Path,
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Normalize and validate a produced artifact.

    Shared by the Python executor and ``jira2pr record``. Returns the
    produced-artifact mapping and any action metadata (pr-author only).
    Raises WorkerOutputError with actionable feedback when invalid.
    """

    output_name = output_path.name

    if not output_path.is_file():
        raise WorkerOutputError(
            source="artifact-validation",
            reason=f"Worker '{worker_slug}' did not write {output_path}",
        )

    try:
        if normalize_artifact(output_path):
            logger.info("Normalized artifact wrapping in %s", output_path)

        validate_artifact(output_path, repo_root=repo_root)

        action_metadata: dict[str, str] = {}
        if worker_slug == "pr-author":
            action_metadata = parse_pr_actions(output_path)

    except ArtifactValidationError as exc:
        logger.warning(
            "Artifact validation failed for worker '%s': %s",
            worker_slug,
            exc,
        )
        raise WorkerOutputError(
            source="artifact-validation",
            reason=str(exc),
            details=[
                (
                    f"Fix {output_name} and check it with "
                    f"`jira2pr validate-artifact {output_path}`."
                )
            ],
        ) from exc

    artifact_content = output_path.read_text(encoding="utf-8")

    logger.info(
        "Produced artifact '%s' (%d characters)",
        output_name,
        len(artifact_content),
    )

    return {output_name: artifact_content}, action_metadata


def _parse_tasks(
    raw_tasks: list[dict],
    kind: str,
) -> list[RepositoryTask]:
    """Convert validated plan entries into RepositoryTask objects."""

    tasks: list[RepositoryTask] = []

    for raw_task in raw_tasks:
        verifies = (
            tuple(raw_task["verifies"])
            if kind == "test"
            else ()
        )

        tasks.append(
            RepositoryTask(
                id=raw_task["id"].strip(),
                kind=kind,
                file_path=raw_task["file_path"].strip(),
                edit_mode=raw_task["edit_mode"],
                instructions=raw_task["instructions"].strip(),
                dependencies=tuple(raw_task["dependencies"]),
                verifies=verifies,
            )
        )

    return tasks


def _load_repository_tasks(
    project: RuntimeProject,
    ticket_key: str,
) -> list[RepositoryTask]:
    """Load repository-editing tasks from the validated plan.yaml."""

    plan_path = (
        project.artifacts_dir(ticket_key)
        / "plan.yaml"
    )

    if not plan_path.is_file():
        raise FileNotFoundError(
            f"Repository worker requires plan.yaml: {plan_path}"
        )

    try:
        data = yaml.safe_load(
            plan_path.read_text(
                encoding="utf-8"
            )
        )
    except yaml.YAMLError as exc:
        raise ValueError(
            f"Unable to parse plan.yaml: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise TypeError(
            "plan.yaml must contain a YAML mapping"
        )

    implementation_tasks = _parse_tasks(
        data.get("tasks"),
        kind="implementation",
    )

    test_tasks = _parse_tasks(
        data.get("tests"),
        kind="test",
    )

    return implementation_tasks + test_tasks


def _check_task_dependencies(
    *,
    task: RepositoryTask,
    completed_tasks: set[str],
) -> None:
    """Ensure all dependencies for a repository task have completed."""

    missing = [
        dependency
        for dependency in task.dependencies
        if dependency not in completed_tasks
    ]

    if missing:
        raise RuntimeError(
            f"Task '{task.id}' cannot execute because dependencies "
            f"have not completed: {', '.join(missing)}"
        )


def _resolve_task_target(
    *,
    task: RepositoryTask,
    repo_root: Path,
) -> Path:
    """Resolve the validated repository target for a task."""

    target = (
        repo_root.resolve()
        / task.file_path
    ).resolve()

    if task.edit_mode == "create":
        target.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

    if task.edit_mode == "delete":
        raise NotImplementedError(
            f"Task '{task.id}' uses edit_mode=delete; "
            "delete tasks are not supported yet"
        )

    return target


_RESUMABLE_FEEDBACK_SOURCES = frozenset({"llm-error", "empty-diff"})


def _resume_task_id(context_dir: Path, state_name: str, task_ids: list[str]) -> str | None:
    """Return the task to resume at, or None to run every task.

    Only task-level failures resume. Review findings and fix-pass results
    change the work across tasks, so those re-run the whole plan.
    """
    path = feedback_path(context_dir, state_name)
    if not path.is_file():
        return None

    data = json.loads(path.read_text(encoding="utf-8"))
    resume_from = data.get("resume_from")
    if data.get("source") not in _RESUMABLE_FEEDBACK_SOURCES or resume_from is None:
        return None
    if resume_from not in task_ids:
        logger.warning(
            "Feedback resumes at task %s, which is not in the plan; running all tasks",
            resume_from,
        )
        return None
    return resume_from


def _read_feedback(context_dir: Path, state_name: str) -> dict | None:
    path = feedback_path(context_dir, state_name)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _has_verification_feedback(context_dir: Path, state_name: str) -> bool:
    """True when pending feedback reports failed tests or lint.

    Only that feedback goes to the test-repair mode. Review findings and
    attempt failures (llm-error, empty-diff) need the normal coder edit path,
    because a test-repair run has nothing to fix when tests already pass.
    """
    path = feedback_path(context_dir, state_name)
    if not path.is_file():
        return False
    return json.loads(path.read_text(encoding="utf-8")).get("source") == "verification"


def _invoke_fix_pass(
    *,
    project: RuntimeProject,
    ticket_key: str,
    state_name: str,
    worker_slug: str,
    tasks: list[RepositoryTask],
    read_files: list[Path],
    repo_root: Path,
    backend: AgentBackend,
) -> None:
    """Run one feedback-driven fix over every plan-authorized file.

    Used when the state is re-entered with failure feedback (failing tests,
    or review findings). The feedback file is already part of ``read_files``.
    The backend decides how to make the attempt. The runtime re-verifies
    afterwards and owns the attempt budget.
    """
    verification = project.verification_config()
    context_dir = project.context_dir(ticket_key=ticket_key)

    edit_files = _edit_scope(tasks, repo_root, context_dir)

    logger.info(
        "Worker '%s' running feedback fix over %d file(s)",
        worker_slug,
        len(edit_files),
    )

    evidence_files = [
        context_dir / name
        for name in ("test-results.txt", "lint-results.txt")
        if (context_dir / name).is_file()
    ]
    read_files = [*read_files, *evidence_files]

    scope = capture_scope(repo_root)

    try:
        backend.fix_repository(
            role=worker_slug,
            instructions=project.agent_path(worker_slug),
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            test_command=verification.get("test_command", ""),
            lint_command=verification.get("lint_command", ""),
        )
    except Exception:
        _settle(
            project=project,
            scope=scope,
            allowed=set(edit_files),
            tasks=tasks,
            context_dir=context_dir,
            state_name=state_name,
        )
        raise

    _settle(
        project=project,
        scope=scope,
        allowed=set(edit_files),
        tasks=tasks,
        context_dir=context_dir,
        state_name=state_name,
    )

    for path in edit_files:
        set_finding_status(
            context_dir=context_dir,
            state_name=state_name,
            file=path.resolve().relative_to(repo_root.resolve()).as_posix(),
            status=FINDING_ADDRESSED,
            only_from=OPEN_FINDING_STATUSES,
        )


def _write_task_context(
    project: RuntimeProject,
    workflow: WorkflowSpec,
    state: StateSpec,
    ticket_key: str,
    task: RepositoryTask,
    review_findings: list[str] | None = None,
) -> Path:
    """Write focused read-only context for one repository-editing task."""

    context_dir = project.context_dir(ticket_key)
    context_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    path = context_dir / f"coder-task-{task.id}.yaml"

    data = {
        "workflow": workflow.name,
        "state": state.name,
        "task": {
            "id": task.id,
            "kind": task.kind,
            "file_path": task.file_path,
            "edit_mode": task.edit_mode,
            "instructions": task.instructions,
            "dependencies": list(task.dependencies),
            "verifies": list(task.verifies),
        },
    }
    if review_findings:
        data["review_findings"] = list(review_findings)

    path.write_text(
        yaml.safe_dump(
            data,
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    logger.debug(
        "Coder task context written to: %s",
        path,
    )

    return path


def _dependency_read_files(
    *,
    task: RepositoryTask,
    tasks: Sequence[RepositoryTask],
    repo_root: Path,
    target_path: Path,
) -> list[Path]:
    """Return current files edited by a task's dependencies.

    Dependent tasks (for example, tests for an earlier implementation task)
    need to see the code they build on. Files that do not exist yet, and the
    task's own editable target, are skipped.
    """

    dependency_ids = set(task.dependencies)
    result: list[Path] = []

    for dependency in tasks:
        if dependency.id not in dependency_ids:
            continue

        path = (repo_root.resolve() / dependency.file_path).resolve()

        if path == target_path or not path.is_file():
            continue

        result.append(path)

    return result


def _build_task_read_files(
    *,
    read_files: list[Path],
    task_context_path: Path,
    dependency_files: Sequence[Path] = (),
) -> list[Path]:
    """Build focused read-only context for one repository-editing task.

    The full ``plan.yaml`` is removed because the runtime has already selected
    the task being executed. The small task-specific context file replaces it,
    reducing model context and discouraging the coder from implementing later
    tasks prematurely. Files edited by the task's dependencies are included so
    the task can build on the code those dependencies produced.
    """

    task_read_files: list[Path] = []

    for path in read_files:
        if path.name == "plan.yaml":
            continue

        task_read_files.append(path)

    task_read_files.extend(dependency_files)
    task_read_files.append(task_context_path)

    # Remove duplicates while preserving order.
    seen: set[Path] = set()
    result: list[Path] = []

    for path in task_read_files:
        resolved = path.resolve()

        if resolved in seen:
            continue

        seen.add(resolved)
        result.append(path)

    return result


def _invoke_repository_worker(
    project: RuntimeProject,
    workflow: WorkflowSpec,
    state: StateSpec,
    ticket_key: str,
    worker_slug: str,
    worker,
    read_files: list[Path],
    repo_root: Path,
    backend: AgentBackend,
) -> tuple[dict[str, str], dict[str, str]]:
    """Execute a repository-editing worker one plan task at a time.

    Used by ``implement_strategy: task``, for models that edit reliably
    only one file at a time.

    Repository workers do not produce workflow artifacts. Instead, the
    validated ``plan.yaml`` is loaded and each implementation task is executed
    sequentially.

    Each task operates on exactly one editable repository file. The worker
    receives:

    - its normal read-only execution context
    - a small task-specific context file
    - exactly one editable repository file

    Task dependencies are checked before execution.

    The implementation remains a single workflow state; task-by-task execution
    is a backend/runtime strategy within that state.
    """
    logger.info(
        "Worker '%s' produces no artifact; using task-based repository editing mode",
        worker_slug,
    )

    tasks = _load_repository_tasks(
        project=project,
        ticket_key=ticket_key,
    )

    logger.info(
        "Worker '%s' will execute %d repository task(s)",
        worker_slug,
        len(tasks),
    )

    completed_tasks: set[str] = set()

    if _has_verification_feedback(
        project.context_dir(ticket_key=ticket_key),
        state.name,
    ):
        _invoke_fix_pass(
            project=project,
            ticket_key=ticket_key,
            state_name=state.name,
            worker_slug=worker_slug,
            tasks=tasks,
            read_files=read_files,
            repo_root=repo_root,
            backend=backend,
        )

        return {}, {}

    resume_task = _resume_task_id(
        project.context_dir(ticket_key=ticket_key),
        state.name,
        [task.id for task in tasks],
    )
    skipping = resume_task is not None
    if skipping:
        logger.info(
            "Resuming at task %s; earlier tasks keep their edits from the previous attempt",
            resume_task,
        )

    context_dir = project.context_dir(ticket_key=ticket_key)
    all_findings = read_findings(context_dir, state.name)
    pending_findings = open_findings(all_findings)
    if all_findings:
        logger.info(
            "Review findings: %d open of %d; only tasks for open findings will run",
            len(pending_findings),
            len(all_findings),
        )
    open_files = {finding["file"] for finding in pending_findings}

    for task in tasks:
        if all_findings and task.file_path not in open_files:
            completed_tasks.add(task.id)
            logger.info(
                "Skipping task %s: no open review finding names %s",
                task.id,
                task.file_path,
            )
            continue

        if skipping:
            if task.id == resume_task:
                skipping = False
            else:
                completed_tasks.add(task.id)
                logger.info(
                    "Skipping task %s: completed in an earlier attempt",
                    task.id,
                )
                continue

        _check_task_dependencies(
            task=task,
            completed_tasks=completed_tasks,
        )

        target_path = _resolve_task_target(
            task=task,
            repo_root=repo_root,
        )

        task_context_path = _write_task_context(
            project=project,
            workflow=workflow,
            state=state,
            ticket_key=ticket_key,
            task=task,
            review_findings=[
                finding["instruction"]
                for finding in pending_findings
                if finding["file"] == task.file_path
            ],
        )

        task_read_files = _build_task_read_files(
            read_files=read_files,
            task_context_path=task_context_path,
            dependency_files=_dependency_read_files(
                task=task,
                tasks=tasks,
                repo_root=repo_root,
                target_path=target_path,
            ),
        )

        logger.info(
            "Executing repository task %s: %s %s",
            task.id,
            task.edit_mode,
            task.file_path,
        )

        logger.debug(
            "Task %s read-only context:\n%s",
            task.id,
            "\n".join(
                f"  - {path}"
                for path in task_read_files
            ),
        )

        logger.debug(
            "Task %s editable file: %s",
            task.id,
            target_path,
        )

        scope = capture_scope(repo_root)

        try:
            backend.edit_repository(
                role=worker_slug,
                instructions=project.agent_path(worker_slug),
                read_files=task_read_files,
                edit_files=[target_path],
                repo_root=repo_root,
                brief=(
                    f"Implement only task {task.id}, described in {task_context_path}. "
                    "Do not implement other plan tasks."
                ),
            )

        except AgentInvocationError as exc:
            _settle(
                project=project,
                scope=scope,
                allowed={target_path},
                tasks=tasks,
                context_dir=context_dir,
                state_name=state.name,
            )
            raise WorkerOutputError(
                source="llm-error",
                reason=f"Task {task.id} failed: coder backend call failed: {exc}",
                resume_from=task.id,
            ) from exc

        except Exception:
            _settle(
                project=project,
                scope=scope,
                allowed={target_path},
                tasks=tasks,
                context_dir=context_dir,
                state_name=state.name,
            )
            logger.exception(
                "Repository task %s failed for worker '%s'",
                task.id,
                worker_slug,
            )
            raise

        # Changes outside the task are recorded for the reviewer, never failed.
        # A task whose file stays unchanged is also not a failure: plan.yaml is guidance.
        _settle(
            project=project,
            scope=scope,
            allowed={target_path},
            tasks=tasks,
            context_dir=context_dir,
            state_name=state.name,
        )

        set_finding_status(
            context_dir=context_dir,
            state_name=state.name,
            file=task.file_path,
            status=FINDING_ADDRESSED,
            only_from=OPEN_FINDING_STATUSES,
        )
        completed_tasks.add(task.id)

        logger.info(
            "Repository task %s completed successfully",
            task.id,
        )

    _invoke_unplanned_findings(
        project=project,
        state=state,
        worker_slug=worker_slug,
        tasks=tasks,
        context_dir=context_dir,
        read_files=read_files,
        repo_root=repo_root,
        backend=backend,
    )

    logger.info(
        "Worker '%s' completed all %d repository task(s)",
        worker_slug,
        len(tasks),
    )

    # Repository-editing workers currently produce no workflow artifacts.
    produced: dict[str, str] = {}

    # Action metadata can be introduced later if repository-editing workers
    # require post-execution actions.
    action_metadata: dict[str, str] = {}

    return produced, action_metadata


def invoke_worker(
    project: RuntimeProject,
    workflow: WorkflowSpec,
    state: StateSpec,
    ticket_key: str,
    backend: AgentBackend,
    context_strategy: ContextStrategy | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Execute the worker assigned to one workflow state.

    The workflow determines required artifact inputs and outputs. Runtime
    capabilities are materialized before invocation, and ContextStrategy
    assembles the worker's read-only execution context.

    Artifact-producing workers write their declared workflow artifact.
    Repository-editing workers modify repository files instead.

    Artifact normalization and deterministic validation happen before an
    artifact is returned to the workflow executor.

    Returns:
        produced_artifacts:
            Mapping of produced artifact name to final contents. Empty for
            repository-editing workers.

        action_metadata:
            Structured metadata required by runtime actions. Empty when no
            runtime actions are declared.
    """
    worker_slug = _require_worker_slug(state)

    logger.info(
        "Invoking worker agent: %s for state: %s",
        worker_slug,
        state.name,
    )

    agent = _require_agent(
        project,
        worker_slug,
    )

    worker = project.workers.get(worker_slug)

    repo_root = project.core_dir.parent

    artifacts_dir = project.artifacts_dir(
        ticket_key
    )
    artifacts_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    context_strategy = (
        context_strategy
        or ContextStrategy()
    )

    read_files = _build_worker_context(
        project=project,
        state=state,
        agent=agent,
        worker_slug=worker_slug,
        ticket_key=ticket_key,
        artifacts_dir=artifacts_dir,
        context_strategy=context_strategy,
    )

    if state.produces:
        return _invoke_artifact_worker(
            project=project,
            workflow=workflow,
            state=state,
            worker_slug=worker_slug,
            worker=worker,
            read_files=read_files,
            artifacts_dir=artifacts_dir,
            repo_root=repo_root,
            backend=backend,
        )

    return _invoke_coder_attempt(
        project=project,
        workflow=workflow,
        state=state,
        ticket_key=ticket_key,
        worker_slug=worker_slug,
        worker=worker,
        read_files=read_files,
        repo_root=repo_root,
        backend=backend,
    )


def _snapshot_files(paths: list[Path]) -> dict[Path, bytes | None]:
    """Return each file's bytes, or None when it does not exist."""
    return {path: path.read_bytes() if path.is_file() else None for path in paths}


def changed_since(scope: ScopeSnapshot) -> list[str]:
    """Repo-relative paths changed anywhere in the repository since ``scope``."""
    return [
        rel
        for rel in find_out_of_scope(scope, allowed=set())
        if not rel.startswith(IGNORED_PREFIXES)
    ]


def _invoke_coder_attempt(
    *,
    project: RuntimeProject,
    workflow: WorkflowSpec,
    state: StateSpec,
    ticket_key: str,
    worker_slug: str,
    worker,
    read_files: list[Path],
    repo_root: Path,
    backend: AgentBackend,
) -> tuple[dict[str, str], dict[str, str]]:
    """Run one repository-editing attempt and classify its outcome.

    The attempt runs in one of three modes:

    - a fix pass, when the pending feedback reports failed tests or lint;
    - ``implement_strategy: plan`` (default): one pass over the whole plan;
    - ``implement_strategy: task``: one invocation per plan task.

    Changes outside the plan never fail an attempt. Only an attempt that changed
    nothing anywhere in the repository fails (``empty-diff``), and so does a
    failed agent run (``llm-error``).
    """
    tasks = _load_repository_tasks(
        project=project,
        ticket_key=ticket_key,
    )

    plan_path = project.artifacts_dir(ticket_key) / "plan.yaml"
    context_dir = project.context_dir(ticket_key=ticket_key)

    ensure_baseline(
        context_dir=context_dir,
        repo_root=repo_root,
        plan_path=plan_path,
    )

    target_paths = _plan_targets(tasks, repo_root)

    pending_verification = _has_verification_feedback(context_dir, state.name)
    prior_feedback = _read_feedback(context_dir, state.name) if pending_verification else None

    before = _snapshot_files(target_paths)
    scope = capture_scope(repo_root)

    strategy = project.execution.implement_strategy
    logger.info("Implement strategy: %s", "fix" if pending_verification else strategy)

    try:
        if strategy == "task" or pending_verification:
            result = _invoke_repository_worker(
                project=project,
                workflow=workflow,
                state=state,
                ticket_key=ticket_key,
                worker_slug=worker_slug,
                worker=worker,
                read_files=read_files,
                repo_root=repo_root,
                backend=backend,
            )
        else:
            result = _invoke_plan_pass(
                project=project,
                state=state,
                ticket_key=ticket_key,
                worker_slug=worker_slug,
                tasks=tasks,
                read_files=read_files,
                repo_root=repo_root,
                backend=backend,
            )
    except AgentInvocationError as exc:
        raise WorkerOutputError(
            source="llm-error",
            reason=f"Coder run failed: {exc}",
        ) from exc

    if not changed_since(scope) and _snapshot_files(target_paths) == before:
        if pending_verification and prior_feedback is not None:
            # The repair failed to change anything, so the verification failure
            # is still the problem. Keep its details for the next attempt.
            raise WorkerOutputError(
                source="verification",
                reason=f"{prior_feedback.get('reason', '')} The repair made no changes.".strip(),
                details=list(prior_feedback.get("details", [])),
            )
        if previous_work_is_complete(
            context_dir=context_dir,
            state_name=state.name,
            repo_root=repo_root,
            plan_path=plan_path,
        ):
            logger.info(
                "No changes in this attempt, but the previous attempt's work is complete; "
                "accepting it"
            )
            return result
        raise WorkerOutputError(
            source="empty-diff",
            reason="The coder made no changes anywhere in the repository in this attempt.",
        )

    return result


def _plan_targets(tasks: Sequence[RepositoryTask], repo_root: Path) -> list[Path]:
    """Return each distinct plan target path, creating parents for create tasks."""

    root = repo_root.resolve()
    targets: list[Path] = []
    for task in tasks:
        target = (root / task.file_path).resolve()
        if task.edit_mode == "create":
            target.parent.mkdir(parents=True, exist_ok=True)
        if target not in targets:
            targets.append(target)
    return targets


def _edit_scope(
    tasks: Sequence[RepositoryTask],
    repo_root: Path,
    context_dir: Path,
) -> list[Path]:
    """Return plan targets plus the ticket's kept unplanned files."""

    targets = _plan_targets(tasks, repo_root)
    root = repo_root.resolve()
    for rel in sorted(active_deviations(context_dir, root)):
        path = (root / rel).resolve()
        if path not in targets:
            targets.append(path)
    return targets


def _settle(
    *,
    project: RuntimeProject,
    scope,
    allowed: set[Path],
    tasks: Sequence[RepositoryTask],
    context_dir: Path,
    state_name: str,
) -> ScopeDecision:
    """Record the attempt's changes outside the plan and revert protected ones."""
    return settle_scope(
        scope,
        allowed=allowed,
        plan_files={task.file_path for task in tasks},
        context_dir=context_dir,
        state_name=state_name,
        settings=project.execution.scope,
    )


# Failures after which the edits already on disk may be complete.
_KEPT_WORK_SOURCES = frozenset({"llm-error", "empty-diff"})


def previous_work_is_complete(
    *,
    context_dir: Path,
    state_name: str,
    repo_root: Path,
    plan_path: Path,
) -> bool:
    """True when a retry that changed nothing still has nothing left to do.

    After a failed agent run or a no-change attempt, the edits of earlier
    attempts stay on disk. If the working tree already differs from the baseline
    (a plan file or a recorded deviation) and no review finding is open, a
    retry that changes nothing is accepted. Tests and the reviewer still judge
    what is on disk.
    """

    feedback = _read_feedback(context_dir, state_name)
    if not feedback or feedback.get("source") not in _KEPT_WORK_SOURCES:
        return False
    if open_findings(read_findings(context_dir, state_name)):
        return False
    if active_deviations(context_dir, repo_root):
        return True

    entries = load_plan_entries(plan_path)
    unchanged = unchanged_plan_tasks(
        context_dir=context_dir,
        repo_root=repo_root,
        plan_path=plan_path,
    )
    return len(unchanged) < len(entries)


def _invoke_unplanned_findings(
    *,
    project: RuntimeProject,
    state: StateSpec,
    worker_slug: str,
    tasks: Sequence[RepositoryTask],
    context_dir: Path,
    read_files: list[Path],
    repo_root: Path,
    backend: AgentBackend,
) -> None:
    """Task mode: address review findings on kept unplanned files.

    Such files have no plan task, so the per-task loop never edits them.
    """

    task_files = {task.file_path for task in tasks}
    extra = [
        item
        for item in open_findings(read_findings(context_dir, state.name))
        if item["file"] not in task_files
    ]
    if not extra:
        return

    root = repo_root.resolve()
    edit_files = sorted({(root / item["file"]).resolve() for item in extra})

    logger.info(
        "Worker '%s' addressing %d finding(s) on unplanned files",
        worker_slug,
        len(extra),
    )

    scope = capture_scope(repo_root)
    before = _snapshot_files(edit_files)

    try:
        backend.edit_repository(
            role=worker_slug,
            instructions=project.agent_path(worker_slug),
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=(
                "The reviewer requested changes to files outside plan.yaml. Address each "
                "finding; revert the file if the finding asks for it:\n"
                + "\n".join(f"- {item['file']}: {item['instruction']}" for item in extra)
            ),
        )
    except AgentInvocationError as exc:
        _settle(
            project=project,
            scope=scope,
            allowed=set(edit_files),
            tasks=tasks,
            context_dir=context_dir,
            state_name=state.name,
        )
        raise WorkerOutputError(
            source="llm-error",
            reason=f"Fixing findings on unplanned files failed: {exc}",
        ) from exc
    except Exception:
        _settle(
            project=project,
            scope=scope,
            allowed=set(edit_files),
            tasks=tasks,
            context_dir=context_dir,
            state_name=state.name,
        )
        raise

    _settle(
        project=project,
        scope=scope,
        allowed=set(edit_files),
        tasks=tasks,
        context_dir=context_dir,
        state_name=state.name,
    )

    # A finding the coder ignored is a failure: the reviewer asked for that change.
    if _snapshot_files(edit_files) == before:
        raise WorkerOutputError(
            source="empty-diff",
            reason=(
                "The coder made no changes for the findings on "
                + ", ".join(item["file"] for item in extra)
                + "."
            ),
        )

    for item in extra:
        set_finding_status(
            context_dir=context_dir,
            state_name=state.name,
            file=item["file"],
            status=FINDING_ADDRESSED,
            only_from=OPEN_FINDING_STATUSES,
        )


def plan_brief(tasks: Sequence[RepositoryTask], findings: Sequence[dict]) -> str:
    """Describe a whole-plan coder pass. Shared with ``jira2pr next``."""

    checklist = "\n".join(
        f"- [ ] {task.id} ({task.edit_mode} {task.file_path})" for task in tasks
    )
    brief = (
        "Implement every task and test in plan.yaml in this single session, in dependency "
        "order. Each task must change its file_path as its edit_mode says. Checklist:\n"
        f"{checklist}"
    )
    if findings:
        brief += (
            "\n\nThe reviewer requested changes. Address each finding; other planned work "
            "is already done and should be left as it is:\n"
            + "\n".join(f"- {item['file']}: {item['instruction']}" for item in findings)
        )
    return brief


def _invoke_plan_pass(
    *,
    project: RuntimeProject,
    state: StateSpec,
    ticket_key: str,
    worker_slug: str,
    tasks: list[RepositoryTask],
    read_files: list[Path],
    repo_root: Path,
    backend: AgentBackend,
) -> tuple[dict[str, str], dict[str, str]]:
    """Implement the whole plan in one invocation.

    Afterwards, changes outside the plan are recorded for the reviewer and
    protected paths are reverted. Plan tasks left unchanged are reported, not failed.
    """

    context_dir = project.context_dir(ticket_key=ticket_key)
    findings = open_findings(read_findings(context_dir, state.name))
    edit_files = _edit_scope(tasks, repo_root, context_dir)

    logger.info(
        "Worker '%s' implementing the whole plan: %d task(s), %d file(s)",
        worker_slug,
        len(tasks),
        len(edit_files),
    )

    scope = capture_scope(repo_root)

    try:
        backend.edit_repository(
            role=worker_slug,
            instructions=project.agent_path(worker_slug),
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=plan_brief(tasks, findings),
        )
    except Exception:
        _settle(
            project=project,
            scope=scope,
            allowed=set(edit_files),
            tasks=tasks,
            context_dir=context_dir,
            state_name=state.name,
        )
        raise

    # Changes outside the plan are recorded for the reviewer, and plan tasks
    # left unchanged are reported, never failed.
    _settle(
        project=project,
        scope=scope,
        allowed=set(edit_files),
        tasks=tasks,
        context_dir=context_dir,
        state_name=state.name,
    )

    for item in findings:
        set_finding_status(
            context_dir=context_dir,
            state_name=state.name,
            file=item["file"],
            status=FINDING_ADDRESSED,
            only_from=OPEN_FINDING_STATUSES,
        )

    return {}, {}

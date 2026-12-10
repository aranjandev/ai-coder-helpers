"""Drive a workflow from its current state to a terminal state.

Objective implementation verification is performed deterministically using
test and lint commands.

The reviewer owns semantic implementation evaluation through review.md and
its trailing review-verdict block.

Supervisor evaluation remains available for workflow states other than
implement and review.

Two ways to drive the same state machine:

- ``run``/``step``: the executor invokes every worker itself through an
  ``AgentBackend`` (agent-CLI drivers).
- ``next_action``/``record`` (the step protocol): an external orchestrator,
  such as an IDE agent, invokes the worker described by ``next_action`` and
  then calls ``record``. Validation, evaluation, transitions, budgets and
  persistence stay here, so both ways behave identically.
"""

from __future__ import annotations

import dataclasses
import getpass
from pathlib import Path

import yaml
from assembler.model import ExecutionPolicy, StateSpec, WorkflowSpec

from runtime.backends.base import AgentBackend
from runtime.backends.driver_backend import DriverBackend
from runtime.drivers.base import AgentInvocation
from runtime.logging_config import get_logger
from runtime.workflow import transitions
from runtime.workflow.approval import (
    APPROVAL_APPROVED,
    APPROVAL_KEY,
    APPROVAL_PENDING,
    AWAITING_APPROVAL,
    MODE_AUTO,
    MODE_HUMAN,
    MODE_NOT_REQUIRED,
    ApprovalError,
    file_sha256,
    now_iso,
    plan_approval_required,
)
from runtime.workflow.branch import ensure_ticket_branch
from runtime.workflow.action_executor import (
    ActionExecutionError,
    execute_actions,
)
from runtime.workflow.deviations import active_deviations
from runtime.workflow.evidence import (
    EvidenceCollectionError,
    ImplementationEvidence,
    run_preflight_tests,
)
from runtime.workflow.feedback import (
    FINDING_ADDRESSED,
    OPEN_FINDING_STATUSES,
    WorkerFeedback,
    WorkerOutputError,
    clear_feedback,
    open_findings,
    open_findings_summary,
    read_findings,
    reopen_addressed_findings,
    set_finding_status,
    write_feedback,
    write_findings,
)
from runtime.workflow.loader import RuntimeProject
from runtime.workflow.review import (
    ReviewDecisionError,
    load_review_decision,
    planned_file_paths,
)
from runtime.workflow.state_manager import (
    StateManager,
    WorkflowState,
)
from runtime.workflow.supervisor_invoker import (
    invoke_supervisor,
    prepare_supervisor,
    read_decision,
)
from runtime.workflow.task_scope import tree_changed_since, tree_fingerprint
from runtime.workflow.verification import (
    check_scope,
    load_plan_entries,
    unchanged_plan_tasks,
    verify_implementation,
)
from runtime.workflow.worker_invoker import (
    finalize_artifact,
    invoke_worker,
    previous_work_is_complete,
)

logger = get_logger("workflow.executor")


def plan_task_count(plan_path: Path) -> int:
    """Count implementation and test tasks in plan.yaml; 0 before it exists."""

    if not plan_path.exists():
        return 0

    try:
        data = yaml.safe_load(plan_path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        # A malformed plan from a failed attempt is handled by plan validation.
        return 0

    if not isinstance(data, dict):
        return 0

    return sum(
        1
        for key in ("tasks", "tests")
        for task in data.get(key) or []
        if isinstance(task, dict)
    )


def effective_iteration_cap(
    workflow: WorkflowSpec,
    policy: ExecutionPolicy,
    task_count: int,
) -> int:
    """Return base + per_task * task_count, or the fixed cap when no per_task is set."""

    base = (
        workflow.max_total_iterations
        if workflow.max_total_iterations is not None
        else policy.max_total_iterations
    )
    if workflow.max_total_iterations_per_task is None:
        return base
    return base + workflow.max_total_iterations_per_task * task_count


class StepProtocolError(RuntimeError):
    """Raised when ``record`` is called without a matching ``next``."""


class _Captured(BaseException):
    """Carries the first invocation a worker would run (``next_action``).

    It derives from BaseException so worker-side ``except Exception``
    cleanup handlers do not intercept it.
    """

    def __init__(self, invocation: AgentInvocation) -> None:
        super().__init__(invocation.role)
        self.invocation = invocation


class _CaptureBackend(DriverBackend):
    """A DriverBackend that records the invocation instead of running it."""

    def execute(self, invocation: AgentInvocation) -> str:
        raise _Captured(invocation)


PENDING_KEY = "pending_step"


class WorkflowExecutor:
    def __init__(
        self,
        project: RuntimeProject,
        backend: AgentBackend,
        *,
        auto_approve: bool = False,
    ) -> None:
        self._project = project
        self._backend = backend
        # Skips the human approval gate (non-interactive runs). Still recorded.
        self._auto_approve = auto_approve
        self._state_manager = StateManager(
            project.core_dir
        )

        logger.debug(
            "WorkflowExecutor initialized with backend: %s",
            backend.__class__.__name__,
        )

    def start(
        self,
        workflow_name: str,
        ticket_key: str,
    ) -> WorkflowState:
        """Create fresh state for a ticket and run the workflow."""

        self.create(workflow_name, ticket_key)
        return self.run(ticket_key)

    def create(
        self,
        workflow_name: str,
        ticket_key: str,
    ) -> WorkflowState:
        """Create fresh state for a ticket without running anything."""

        logger.info(
            "Starting new workflow: %s for ticket: %s",
            workflow_name,
            ticket_key,
        )

        workflow = self._project.workflow(workflow_name)

        return self._state_manager.create(
            ticket_key,
            workflow_name,
            workflow.initial_state,
        )

    def resume(
        self,
        ticket_key: str,
    ) -> WorkflowState:
        """Continue a previously started workflow from saved state."""

        logger.info(
            "Resuming workflow for ticket: %s",
            ticket_key,
        )

        return self.run(
            ticket_key
        )

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    def _evaluate_preflight(
        self,
        *,
        ticket_key: str,
    ) -> tuple[
        str,
        dict,
        WorkerFeedback | None,
        ImplementationEvidence | None,
    ]:
        """Run the test command on the unmodified repository. Any failure escalates."""

        try:
            result = run_preflight_tests(project=self._project, ticket_key=ticket_key)
        except EvidenceCollectionError as exc:
            reason = f"Preflight tests could not run: {exc}"
            logger.warning(reason)
            return "escalate", {"outcome": "escalate", "reason": reason, "violations": []}, None, None

        if result is None or result.passed:
            return (
                "success",
                {
                    "outcome": "success",
                    "reason": "Preflight tests passed on the unmodified repository."
                    if result is not None
                    else "No test command configured; preflight tests skipped.",
                    "violations": [],
                },
                None,
                None,
            )

        reason = (
            "Preflight tests fail on the unmodified repository "
            f"(exit code {result.exit_code}). Fix the failing tests before running the "
            "workflow, so that failures already in the repository are not attributed to "
            "the implementation. Results: "
            f"{self._project.context_dir(ticket_key) / 'preflight-test-results.txt'}"
        )
        logger.warning(reason)
        return "escalate", {"outcome": "escalate", "reason": reason, "violations": []}, None, None

    def _evaluate_verification(
        self,
        *,
        ticket_key: str,
    ) -> tuple[
        str,
        dict,
        WorkerFeedback | None,
        ImplementationEvidence | None,
    ]:
        """Run the deterministic implementation checks. Repair is the coder's job."""

        report = verify_implementation(self._project, ticket_key)
        evidence = report.evidence

        if report.passed:
            logger.info(
                "Deterministic verification passed: tests and lint succeeded"
            )

            return (
                "success",
                {
                    "outcome": "success",
                    "reason": (
                        "Deterministic verification passed: "
                        "tests and lint succeeded."
                    ),
                    "violations": [],
                },
                None,
                evidence,
            )

        reason = "Deterministic verification failed: " + " ".join(report.reasons())

        details: list[str] = []
        if evidence is not None:
            details += [
                f"Test results: {evidence.test_results_path}",
                f"Lint results: {evidence.lint_results_path}",
            ]

        feedback = WorkerFeedback(
            source="verification",
            reason=reason,
            details=tuple(details),
        )

        violations: list[str] = []
        if evidence is not None and not evidence.tests_passed:
            violations.append("tests_pass")
        if evidence is not None and not evidence.lint_passed:
            violations.append("lint_pass")

        return (
            "failure",
            {
                "outcome": "failure",
                "reason": reason,
                "violations": violations,
            },
            feedback,
            evidence,
        )

    def _evaluate_review(
        self,
        *,
        ticket_key: str,
    ) -> tuple[
        str,
        dict,
        WorkerFeedback | None,
        ImplementationEvidence | None,
    ]:
        """Use the reviewer's own verdict to determine the review outcome."""

        review_path = (
            self._project.artifacts_dir(ticket_key)
            / "review.md"
        )

        try:
            # Kept unplanned files may be named too, so the reviewer can reject them.
            # Every unplanned file and every plan task with no change must be
            # mentioned, so the reviewer accepts or rejects each one explicitly.
            context_dir = self._project.context_dir(ticket_key)
            repo_root = self._project.core_dir.parent
            plan_path = self._project.artifacts_dir(ticket_key) / "plan.yaml"
            decision = load_review_decision(
                review_path,
                allowed_files=planned_file_paths(plan_path)
                | frozenset(active_deviations(context_dir, repo_root)),
                must_mention=frozenset(active_deviations(context_dir, repo_root))
                | frozenset(
                    task["file_path"]
                    for task in unchanged_plan_tasks(
                        context_dir=context_dir,
                        repo_root=repo_root,
                        plan_path=plan_path,
                    )
                ),
            )
        except ReviewDecisionError as exc:
            reason = str(exc)
            logger.warning(
                "Review artifact rejected (invalid_output): %s",
                reason,
            )

            feedback = WorkerFeedback(
                source="review-validation",
                reason=reason,
                details=(),
            )

            return (
                "invalid_output",
                {
                    "outcome": "invalid_output",
                    "reason": reason,
                    "violations": [],
                },
                feedback,
                None,
            )

        logger.info(
            "Reviewer verdict: %s",
            decision.verdict,
        )

        logger.info(
            "Reviewer reason: %s",
            decision.reason,
        )

        if decision.verdict == "approve":
            return (
                "success",
                {
                    "outcome": "success",
                    "reason": decision.reason,
                    "violations": [],
                },
                None,
                None,
            )

        if decision.verdict == "escalate":
            return (
                "escalate",
                {
                    "outcome": "escalate",
                    "reason": decision.reason,
                    "violations": [],
                },
                None,
                None,
            )

        if decision.verdict != "changes_requested":
            raise RuntimeError(
                "Unsupported review verdict: "
                f"{decision.verdict}"
            )

        logger.info(
            "Reviewer requested implementation changes; "
            "routing review findings to implement"
        )

        return (
            "failure",
            {
                "outcome": "failure",
                "reason": decision.reason,
                "violations": [],
            },
            WorkerFeedback(
                source="review",
                reason=decision.reason,
                details=("Blocking findings are in the review artifact: review.md",),
                findings=tuple((item.file, item.instruction) for item in decision.findings),
            ),
            None,
        )

    def _evaluate(
        self,
        *,
        ticket_key: str,
        workflow: WorkflowSpec,
        current: StateSpec,
        produced: dict[str, str],
    ) -> tuple[str, dict, WorkerFeedback | None, ImplementationEvidence | None]:
        """Judge a completed visit: deterministic checks, reviewer verdict, or supervisor."""

        if current.kind == "preflight":
            return self._evaluate_preflight(ticket_key=ticket_key)

        if current.kind == "verification":
            return self._evaluate_verification(ticket_key=ticket_key)

        if current.worker == "reviewer":
            return self._evaluate_review(ticket_key=ticket_key)

        if not current.supervised:
            return (
                "success",
                {
                    "outcome": "success",
                    "reason": "Worker completed; supervisor evaluation is disabled for this state.",
                    "violations": [],
                },
                None,
                None,
            )

        logger.debug("Invoking supervisor for state: %s", current.name)

        result = invoke_supervisor(
            self._project,
            workflow,
            current,
            ticket_key,
            produced,
            self._backend,
        )

        return self._supervisor_outcome(result)

    @staticmethod
    def _supervisor_outcome(
        result: dict,
    ) -> tuple[str, dict, WorkerFeedback | None, ImplementationEvidence | None]:
        outcome = result["outcome"]

        logger.info(
            "Supervisor outcome: %s, Reason: %s",
            outcome,
            result.get("reason", "N/A"),
        )

        feedback = _feedback_from_supervisor(result) if outcome != "success" else None
        return outcome, result, feedback, None

    @staticmethod
    def _worker_failure(
        exc: WorkerOutputError,
    ) -> tuple[str, dict, WorkerFeedback | None, ImplementationEvidence | None]:
        feedback = exc.feedback
        # A malformed artifact is unusable output: it routes to the state's
        # `invalid_output` transition when declared (otherwise like failure).
        outcome = "invalid_output" if feedback.source == "artifact-validation" else "failure"
        result = {
            "outcome": outcome,
            "reason": feedback.reason,
            "feedback": "\n".join(feedback.details) if feedback.details else "",
            "violations": [],
        }
        return outcome, result, feedback, None

    # ------------------------------------------------------------------
    # Human approval gate
    # ------------------------------------------------------------------

    def _gate_for_approval(
        self,
        ticket_key: str,
        state: WorkflowState,
        current: StateSpec,
        *,
        reason: str = "",
    ) -> None:
        """Pause for approval of ``current``'s artifact, or record why not."""

        artifact = current.produces[0]
        artifacts_dir = self._project.artifacts_dir(ticket_key)
        record = {
            "state": current.name,
            "artifact": artifact,
            "artifact_hash": file_sha256(artifacts_dir / artifact),
            "reason": reason,
        }

        if self._auto_approve:
            mode = MODE_AUTO
        elif not plan_approval_required(artifacts_dir / "requirements.md"):
            mode = MODE_NOT_REQUIRED
        else:
            logger.info(
                "State '%s' succeeded; waiting for approval of %s",
                current.name,
                artifact,
            )
            state.status = AWAITING_APPROVAL
            state.metadata[APPROVAL_KEY] = {
                **record,
                "status": APPROVAL_PENDING,
                "requested_at": now_iso(),
            }
            return

        logger.info("Approval of %s recorded without a human (%s)", artifact, mode)
        state.metadata[APPROVAL_KEY] = {
            **record,
            "status": APPROVAL_APPROVED,
            "mode": mode,
            "approved_at": now_iso(),
        }

    def _approval_pending(
        self,
        ticket_key: str,
        state: WorkflowState,
        workflow: WorkflowSpec,
    ) -> bool:
        """True when the run must stop for a human approval.

        An approval covers one exact artifact. If the approved artifact changed
        since (for example plan.yaml was edited by hand), approval is requested
        again before the run goes on.
        """

        approval = state.metadata.get(APPROVAL_KEY)
        if not isinstance(approval, dict):
            return False

        gated = workflow.states[approval["state"]]

        if state.status == AWAITING_APPROVAL:
            if not self._auto_approve:
                return True
            self._record_approval(ticket_key, state, approval, mode=MODE_AUTO)
            self._state_manager.save(ticket_key, state)
            return False

        if (
            approval.get("status") != APPROVAL_APPROVED
            or approval.get("mode") != MODE_HUMAN
            or state.current_state == gated.name
        ):
            return False

        current_hash = file_sha256(
            self._project.artifacts_dir(ticket_key) / approval["artifact"]
        )
        if current_hash == approval.get("artifact_hash"):
            return False

        logger.warning(
            "%s changed after it was approved; approval is required again",
            approval["artifact"],
        )
        self._gate_for_approval(
            ticket_key,
            state,
            gated,
            reason=f"{approval['artifact']} changed after it was approved.",
        )
        self._state_manager.save(ticket_key, state)
        return state.status == AWAITING_APPROVAL

    def _record_approval(
        self,
        ticket_key: str,
        state: WorkflowState,
        approval: dict,
        *,
        mode: str,
        approver: str | None = None,
    ) -> None:
        artifact_path = self._project.artifacts_dir(ticket_key) / approval["artifact"]
        approval.update(
            status=APPROVAL_APPROVED,
            mode=mode,
            artifact_hash=file_sha256(artifact_path),
            approved_by=approver or mode,
            approved_at=now_iso(),
        )
        state.status = "active"
        state.metadata.pop(PENDING_KEY, None)
        state.record_history(
            f"{approval['state']}-approval",
            self._approval_attempt(state, approval["state"]),
            "approved",
            notes=f"{approval['artifact']} approved by {approval['approved_by']}",
        )

    @staticmethod
    def _approval_attempt(state: WorkflowState, state_name: str) -> int:
        return (
            sum(
                1
                for entry in state.history
                if entry.get("state") == f"{state_name}-approval"
            )
            + 1
        )

    def _awaiting_approval(self, ticket_key: str) -> tuple[WorkflowState, dict]:
        state = self._state_manager.load(ticket_key)
        approval = state.metadata.get(APPROVAL_KEY)

        if state.status != AWAITING_APPROVAL or not isinstance(approval, dict):
            raise ApprovalError(
                f"{ticket_key} is not waiting for approval (status: {state.status})."
            )

        return state, approval

    def approve(
        self,
        ticket_key: str,
        *,
        approver: str | None = None,
    ) -> WorkflowState:
        """Approve the artifact the run is waiting on. ``resume`` continues the run."""

        state, approval = self._awaiting_approval(ticket_key)
        artifact_path = self._project.artifacts_dir(ticket_key) / approval["artifact"]

        if not artifact_path.is_file():
            raise ApprovalError(f"Cannot approve: {artifact_path} does not exist.")

        self._record_approval(
            ticket_key,
            state,
            approval,
            mode=MODE_HUMAN,
            approver=approver or _current_user(),
        )
        self._state_manager.save(ticket_key, state)

        logger.info("%s approved for %s", approval["artifact"], ticket_key)
        return state

    def reject(
        self,
        ticket_key: str,
        feedback: str,
        *,
        approver: str | None = None,
    ) -> WorkflowState:
        """Send the artifact back to its worker with the human's feedback."""

        feedback = feedback.strip()
        if not feedback:
            raise ApprovalError("A rejection needs feedback for the worker.")

        state, approval = self._awaiting_approval(ticket_key)
        gated_name = approval["state"]
        artifact_path = self._project.artifacts_dir(ticket_key) / approval["artifact"]

        write_feedback(
            context_dir=self._project.context_dir(ticket_key),
            state_name=gated_name,
            attempt=sum(1 for entry in state.history if entry.get("state") == gated_name) + 1,
            feedback=WorkerFeedback(
                source="human-approval",
                reason=(
                    f"A human reviewer rejected {approval['artifact']}. "
                    "Revise it to address this feedback."
                ),
                details=(feedback, f"Rejected artifact: {artifact_path}"),
            ),
        )

        state.record_history(
            f"{gated_name}-approval",
            self._approval_attempt(state, gated_name),
            "rejected",
            notes=f"{approver or _current_user()}: {feedback}",
        )
        state.metadata.pop(APPROVAL_KEY, None)
        state.metadata.pop(PENDING_KEY, None)
        state.status = "active"
        state.current_state = gated_name
        self._state_manager.save(ticket_key, state)

        logger.info("%s rejected for %s; returning to '%s'", approval["artifact"], ticket_key, gated_name)
        return state

    # ------------------------------------------------------------------
    # Visit lifecycle
    # ------------------------------------------------------------------

    def _load(self, ticket_key: str) -> tuple[WorkflowState, WorkflowSpec, StateSpec]:
        state = self._state_manager.load(ticket_key)
        workflow = self._project.workflow(state.workflow)
        return state, workflow, workflow.states[state.current_state]

    def _ensure_branch(self, ticket_key: str, workflow: WorkflowSpec) -> None:
        """Work on the ticket branch before any worker edits files."""

        ensure_ticket_branch(
            self._project.core_dir.parent,
            workflow.name,
            ticket_key,
        )

    def _finish_if_terminal(
        self,
        ticket_key: str,
        state: WorkflowState,
        current: StateSpec,
    ) -> bool:
        if not current.terminal:
            return False

        state.status = (
            "completed"
            if current.outcome == "success"
            else "escalated"
        )
        state.metadata.pop(PENDING_KEY, None)

        self._state_manager.save(ticket_key, state)

        logger.info(
            "Workflow reached terminal state: %s (outcome=%s)",
            current.name,
            current.outcome,
        )
        logger.info("Final status: %s", state.status)
        return True

    def _escalate_if_capped(
        self,
        ticket_key: str,
        state: WorkflowState,
        workflow: WorkflowSpec,
        current: StateSpec,
    ) -> bool:
        policy = self._project.execution_policy

        max_total_iterations = effective_iteration_cap(
            workflow,
            policy,
            plan_task_count(
                self._project.artifacts_dir(ticket_key)
                / "plan.yaml"
            ),
        )

        if state.total_iterations < max_total_iterations:
            return False

        logger.warning(
            "Global iteration cap (%d) exceeded at state %s. "
            "Escalating due to possible transition cycle.",
            max_total_iterations,
            current.name,
        )

        state.record_escalation(
            current.name,
            (
                "global iteration cap "
                f"({max_total_iterations}) exceeded; "
                "possible transition cycle"
            ),
        )
        state.current_state = policy.terminal_escalated_state
        state.metadata.pop(PENDING_KEY, None)

        self._state_manager.save(ticket_key, state)
        return True

    @staticmethod
    def _begin_visit(state: WorkflowState, current: StateSpec) -> int:
        """Count the visit and return its attempt number."""

        state.total_iterations += 1

        # Visit number of this state in the run (budgets may be shared, so
        # retry_counts is not a per-state attempt counter).
        attempt = (
            sum(
                1
                for entry in state.history
                if entry.get("state") == current.name
            )
            + 1
        )

        logger.info(
            "Processing state: %s (attempt %d, total iterations: %d)",
            current.name,
            attempt,
            state.total_iterations,
        )
        return attempt

    def _apply(
        self,
        *,
        ticket_key: str,
        state: WorkflowState,
        workflow: WorkflowSpec,
        current: StateSpec,
        attempt: int,
        outcome: str,
        result: dict,
        feedback: WorkerFeedback | None,
        produced: dict[str, str],
        action_metadata: dict[str, str],
    ) -> None:
        """Persist the outcome of a visit and transition to the next state."""

        policy = self._project.execution_policy
        context_dir = self._project.context_dir(ticket_key)
        state.metadata.pop(PENDING_KEY, None)

        # ------------------------------------------------------
        # Clear the state's own feedback once it succeeds
        # ------------------------------------------------------

        if outcome == "success":
            clear_feedback(
                context_dir=context_dir,
                state_name=current.name,
            )

        # ------------------------------------------------------
        # Register produced artifacts
        # ------------------------------------------------------

        for name in produced:
            if name not in state.artifacts:
                state.artifacts.append(
                    name
                )

        # ------------------------------------------------------
        # Resolve transition
        # ------------------------------------------------------

        transition = transitions.next_state(
            workflow,
            current.name,
            outcome,
            state.retry_counts,
            policy,
            counter_name=(
                f"{current.name}:{feedback.resume_from}"
                if feedback is not None and feedback.resume_from
                else None
            ),
        )

        state.retry_counts = (
            transition.retry_counts
        )

        # ------------------------------------------------------
        # Hand failure feedback to the state that acts on it.
        #
        # Feedback is addressed to the transition target, so a
        # failure routed to implement (from run-tests or review)
        # is read by the coder on its next attempt. When the run
        # escalates to a terminal state, the feedback stays with the
        # failing state so the file always describes the latest failure.
        # ------------------------------------------------------

        if outcome in ("failure", "invalid_output") and feedback is not None:
            feedback_state = (
                current.name
                if workflow.states[transition.next_state].terminal
                else transition.next_state
            )
            feedback_file = write_feedback(
                context_dir=context_dir,
                state_name=feedback_state,
                attempt=attempt,
                feedback=feedback,
            )

            logger.info(
                "Saved retry feedback for state '%s': %s",
                feedback_state,
                feedback_file,
            )

            if feedback.findings:
                findings_file = write_findings(
                    context_dir=context_dir,
                    state_name=feedback_state,
                    findings=[
                        {"file": file, "instruction": instruction}
                        for file, instruction in feedback.findings
                    ],
                )
                logger.info(
                    "Saved %d review finding(s) for state '%s': %s",
                    len(feedback.findings),
                    feedback_state,
                    findings_file,
                )

        if outcome == "failure" and current.kind == "verification":
            # Tests or lint failed, so changes already marked addressed
            # are no longer trusted until the coder fixes them again.
            reopen_addressed_findings(
                context_dir=context_dir,
                state_name=transition.next_state,
            )

        state.open_findings = open_findings_summary(
            context_dir=context_dir,
            state_names=list(workflow.states),
        )

        # ------------------------------------------------------
        # Runtime action capabilities
        #
        # Action states are not recorded as successful until their
        # actions have completed successfully.
        # ------------------------------------------------------

        worker_binding = (
            self._project.workers.get(
                current.worker
            )
        )

        if (
            worker_binding
            and worker_binding.actions
            and outcome == "success"
        ):
            logger.info(
                "Executing actions for state: %s",
                current.name,
            )

            logger.debug(
                "Action metadata for state '%s': %r",
                current.name,
                action_metadata,
            )

            try:
                action_result = execute_actions(
                    self._project,
                    current,
                    ticket_key,
                    action_metadata,
                    self._project.core_dir.parent,
                    state.metadata.get(
                        "pr_number"
                    ),
                )

                state.metadata.update(
                    action_result
                )

                logger.info(
                    "Actions completed: %s",
                    action_result,
                )

            except ActionExecutionError:
                logger.exception(
                    "Action execution failed"
                )
                raise

        # ------------------------------------------------------
        # Record history
        # ------------------------------------------------------

        state.record_history(
            current.name,
            attempt,
            outcome,
            notes=result.get(
                "reason",
                "",
            ),
        )

        # ------------------------------------------------------
        # Escalation tracking
        # ------------------------------------------------------

        if (
            transition
            .escalated_due_to_retry_exhaustion
        ):
            logger.warning(
                "Escalating due to retry attempts "
                "exhausted for state: %s",
                current.name,
            )

            state.record_escalation(
                current.name,
                "retry attempts exhausted",
            )

        elif outcome == "escalate":
            reason = result.get(
                "reason",
                "",
            )

            logger.warning(
                "Escalating state '%s': %s",
                current.name,
                reason,
            )

            state.record_escalation(
                current.name,
                reason,
            )

        # ------------------------------------------------------
        # Advance workflow
        # ------------------------------------------------------

        state.current_state = (
            transition.next_state
        )

        logger.info(
            "Transitioning to next state: %s",
            transition.next_state,
        )

        if outcome == "success" and current.approval:
            self._gate_for_approval(
                ticket_key,
                state,
                current,
            )

        self._state_manager.save(
            ticket_key,
            state,
        )

        logger.debug(
            "State saved for ticket: %s",
            ticket_key,
        )

    # ------------------------------------------------------------------
    # Executor-driven loop
    # ------------------------------------------------------------------

    def run(
        self,
        ticket_key: str,
    ) -> WorkflowState:
        """Run or resume a workflow until it reaches a terminal state."""

        logger.info(
            "Running workflow for ticket: %s",
            ticket_key,
        )

        while True:
            state, finished = self.step(ticket_key)
            if finished:
                return state

    def step(
        self,
        ticket_key: str,
    ) -> tuple[WorkflowState, bool]:
        """Run one state visit. Return the state and whether the run finished."""

        state, workflow, current = self._load(ticket_key)
        state.metadata.pop(PENDING_KEY, None)

        if self._finish_if_terminal(ticket_key, state, current):
            return state, True

        if self._approval_pending(ticket_key, state, workflow):
            return state, True

        self._ensure_branch(ticket_key, workflow)

        if self._escalate_if_capped(ticket_key, state, workflow, current):
            return state, False

        attempt = self._begin_visit(state, current)

        try:
            produced: dict[str, str] = {}
            action_metadata: dict[str, str] = {}

            try:
                if current.kind == "worker":
                    produced, action_metadata = invoke_worker(
                        project=self._project,
                        workflow=workflow,
                        state=current,
                        ticket_key=ticket_key,
                        backend=self._backend,
                    )
            except WorkerOutputError as exc:
                logger.warning(
                    "Worker output failed validation for state '%s': %s",
                    current.name,
                    exc,
                )
                outcome, result, feedback, _ = self._worker_failure(exc)
            else:
                outcome, result, feedback, _ = self._evaluate(
                    ticket_key=ticket_key,
                    workflow=workflow,
                    current=current,
                    produced=produced,
                )

            self._apply(
                ticket_key=ticket_key,
                state=state,
                workflow=workflow,
                current=current,
                attempt=attempt,
                outcome=outcome,
                result=result,
                feedback=feedback,
                produced=produced,
                action_metadata=action_metadata,
            )

        except Exception:
            logger.exception(
                "Error during workflow execution at state %s",
                current.name,
            )
            raise

        return state, False

    # ------------------------------------------------------------------
    # Step protocol (external orchestrators)
    # ------------------------------------------------------------------

    def next_action(
        self,
        ticket_key: str,
    ) -> dict:
        """Describe the next thing an external orchestrator must do.

        Returns one of:

        - ``{"action": "done", "status": ...}`` at a terminal state;
        - ``{"action": "invoke", ...}``: run the named agent with ``message``,
          then call ``record``;
        - ``{"action": "evaluate", ...}``: run the supervisor with
          ``message``, save its JSON reply to ``decision_file``, then call
          ``record``;
        - ``{"action": "record", ...}``: no agent is needed (verification);
          call ``record`` directly.

        Calling it again before ``record`` returns the same step.
        """

        state, workflow, current = self._load(ticket_key)

        if self._finish_if_terminal(ticket_key, state, current):
            return {"action": "done", "ticket": ticket_key, "status": state.status, "state": current.name}

        if self._approval_pending(ticket_key, state, workflow):
            approval = state.metadata[APPROVAL_KEY]
            return {
                "action": "await_approval",
                "ticket": ticket_key,
                "state": approval["state"],
                "artifact": str(self._project.artifacts_dir(ticket_key) / approval["artifact"]),
                "reason": approval.get("reason", ""),
                "approve": f"jira2pr approve {ticket_key}",
                "reject": f'jira2pr approve {ticket_key} --reject --feedback "<what to change>"',
            }

        self._ensure_branch(ticket_key, workflow)

        pending = state.metadata.get(PENDING_KEY)
        if not pending or pending.get("state") != current.name:
            if self._escalate_if_capped(ticket_key, state, workflow, current):
                return self.next_action(ticket_key)

            pending = {
                "state": current.name,
                "attempt": self._begin_visit(state, current),
                "phase": "worker",
            }
            state.metadata[PENDING_KEY] = pending
            self._state_manager.save(ticket_key, state)

        base = {
            "ticket": ticket_key,
            "state": current.name,
            "attempt": pending["attempt"],
            "record": f"jira2pr record {ticket_key}",
        }

        if pending["phase"] == "evaluate":
            request = prepare_supervisor(
                self._project,
                workflow,
                current,
                ticket_key,
                dict.fromkeys(pending.get("produced", []), ""),
            )
            invocation = self._capture(
                lambda backend: backend.produce_structured(
                    role="supervisor",
                    instructions=self._project.agent_path("supervisor"),
                    read_files=request.read_files,
                    output_file=request.decision_path,
                    repo_root=self._project.core_dir.parent,
                    json_schema=request.json_schema,
                )
            )
            return {
                "action": "evaluate",
                **base,
                **_invocation_fields(invocation),
                "decision_file": str(request.decision_path),
            }

        if current.kind != "worker":
            return {"action": "record", **base}

        invocation = self._capture(
            lambda backend: invoke_worker(
                project=self._plan_mode_project(),
                workflow=workflow,
                state=current,
                ticket_key=ticket_key,
                backend=backend,
            )
        )

        if current.worker == "coder" and "before" not in pending:
            pending["before"] = tree_fingerprint(
                self._project.core_dir.parent.resolve(),
                self._plan_target_paths(ticket_key),
            )
            state.metadata[PENDING_KEY] = pending
            self._state_manager.save(ticket_key, state)

        return {"action": "invoke", **base, **_invocation_fields(invocation)}

    def record(
        self,
        ticket_key: str,
        *,
        external_supervisor: bool = True,
    ) -> dict:
        """Validate, evaluate and transition the step started by ``next_action``.

        With ``external_supervisor`` (the default), a state that needs the
        supervisor moves to an ``evaluate`` phase instead of running the
        supervisor here; the orchestrator gets it from ``next_action``.
        """

        state, workflow, current = self._load(ticket_key)
        pending = state.metadata.get(PENDING_KEY)

        if not pending or pending.get("state") != current.name:
            raise StepProtocolError(
                f"No step in progress for {ticket_key} at state '{current.name}'. "
                f"Run `jira2pr next {ticket_key}` first."
            )

        attempt = int(pending["attempt"])
        produced: dict[str, str] = {}
        action_metadata: dict[str, str] = dict(pending.get("action_metadata") or {})

        if pending["phase"] == "evaluate":
            request = prepare_supervisor(
                self._project,
                workflow,
                current,
                ticket_key,
                dict.fromkeys(pending.get("produced", []), ""),
            )
            produced = dict.fromkeys(pending.get("produced", []), "")
            outcome, result, feedback, _ = self._supervisor_outcome(read_decision(request))
        else:
            try:
                produced, action_metadata = self._collect_external_output(
                    ticket_key=ticket_key,
                    current=current,
                    pending=pending,
                )
            except WorkerOutputError as exc:
                outcome, result, feedback, _ = self._worker_failure(exc)
            else:
                needs_supervisor = (
                    current.kind == "worker"
                    and current.worker != "reviewer"
                    and current.supervised
                )
                if needs_supervisor and external_supervisor:
                    pending.update(
                        phase="evaluate",
                        produced=list(produced),
                        action_metadata=action_metadata,
                    )
                    state.metadata[PENDING_KEY] = pending
                    self._state_manager.save(ticket_key, state)
                    return {
                        "ticket": ticket_key,
                        "state": current.name,
                        "outcome": "pending-evaluation",
                        "next": f"jira2pr next {ticket_key}",
                    }

                outcome, result, feedback, _ = self._evaluate(
                    ticket_key=ticket_key,
                    workflow=workflow,
                    current=current,
                    produced=produced,
                )

        self._apply(
            ticket_key=ticket_key,
            state=state,
            workflow=workflow,
            current=current,
            attempt=attempt,
            outcome=outcome,
            result=result,
            feedback=feedback,
            produced=produced,
            action_metadata=action_metadata,
        )

        return {
            "ticket": ticket_key,
            "state": current.name,
            "outcome": outcome,
            "reason": result.get("reason", ""),
            "feedback": result.get("feedback", ""),
            "next_state": state.current_state,
            "status": state.status,
            "next": f"jira2pr next {ticket_key}",
        }

    def _collect_external_output(
        self,
        *,
        ticket_key: str,
        current: StateSpec,
        pending: dict,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Validate what an externally run worker left on disk."""

        if current.kind != "worker":
            return {}, {}

        repo_root = self._project.core_dir.parent.resolve()

        if current.produces:
            output_path = self._project.artifacts_dir(ticket_key) / current.produces[0]
            return finalize_artifact(
                worker_slug=current.worker,
                output_path=output_path,
                repo_root=repo_root,
            )

        context_dir = self._project.context_dir(ticket_key)
        plan_path = self._project.artifacts_dir(ticket_key) / "plan.yaml"
        # Records changes outside the plan and reverts protected ones. Never fails.
        check_scope(
            context_dir=context_dir,
            repo_root=repo_root,
            plan_path=plan_path,
            settings=self._project.execution.scope,
            state_name=current.name,
        )

        before = pending.get("before")
        if (
            before is not None
            and not tree_changed_since(before, repo_root, self._plan_target_paths(ticket_key))
            and not previous_work_is_complete(
                context_dir=context_dir,
                state_name=current.name,
                repo_root=repo_root,
                plan_path=plan_path,
            )
        ):
            raise WorkerOutputError(
                source="empty-diff",
                reason="The coder made no changes anywhere in the repository in this attempt.",
            )

        for item in open_findings(read_findings(context_dir, current.name)):
            set_finding_status(
                context_dir=context_dir,
                state_name=current.name,
                file=item["file"],
                status=FINDING_ADDRESSED,
                only_from=OPEN_FINDING_STATUSES,
            )

        return {}, {}

    def _plan_target_paths(self, ticket_key: str) -> list[Path]:
        """The plan's files, which a coder's before/after comparison always covers."""

        plan_path = self._project.artifacts_dir(ticket_key) / "plan.yaml"
        if not plan_path.is_file():
            return []
        root = self._project.core_dir.parent.resolve()
        return [root / entry.file_path for entry in load_plan_entries(plan_path)]

    def _plan_mode_project(self) -> RuntimeProject:
        """External harnesses edit many files at once: always use plan mode."""

        return dataclasses.replace(
            self._project,
            execution=dataclasses.replace(
                self._project.execution,
                implement_strategy="plan",
            ),
        )

    def _capture(self, call) -> AgentInvocation:
        backend = _CaptureBackend(self._project.execution)
        try:
            call(backend)
        except _Captured as captured:
            return captured.invocation
        raise RuntimeError("The step did not request an agent invocation")


def _current_user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return "unknown"


def _invocation_fields(invocation: AgentInvocation) -> dict:
    return {
        "agent": invocation.role,
        "model": invocation.model,
        "instructions": str(invocation.instructions) if invocation.instructions else None,
        "message": invocation.message,
        "output_file": str(invocation.output_file) if invocation.output_file else None,
        "write_scope": [str(path) for path in invocation.write_scope],
        "edit_files": [str(path) for path in invocation.edit_files],
        "tools": sorted(invocation.tools),
    }


def _feedback_from_supervisor(
    result: dict,
) -> WorkerFeedback:
    """Convert a supervisor rejection into retry feedback."""

    details: list[str] = []

    supervisor_feedback = result.get(
        "feedback",
        "",
    )

    if supervisor_feedback:
        details.append(
            str(
                supervisor_feedback
            )
        )

    violations = result.get(
        "violations",
        [],
    )

    if isinstance(
        violations,
        list,
    ):
        details.extend(
            str(violation)
            for violation in violations
            if violation
        )

    return WorkerFeedback(
        source="supervisor",
        reason=str(
            result.get(
                "reason",
                "Supervisor rejected worker output",
            )
        ),
        details=tuple(
            details
        ),
    )
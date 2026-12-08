"""End-to-end tests for the workflow executor, driven entirely by MockBackend
(no network, no agent CLIs, no real git/test/lint subprocesses).
"""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from assembler.platforms.runtime import RuntimeAssembler
from assembler.registry import CanonicalRegistry
from assembler.writer import FileWriter
from runtime.backends.mock import DEFAULT_PLAN, MockBackend
from runtime.drivers.base import AgentInvocationError
from runtime.workflow.approval import ApprovalError
from runtime.workflow.deviations import ScopeDecision
from runtime.workflow.executor import (
    WorkflowExecutor,
    effective_iteration_cap,
    plan_task_count,
)
from runtime.workflow.feedback import feedback_path
from runtime.workflow.loader import RuntimeProject
from runtime.workflow.state_manager import StateManager

CANONICAL_DIR = Path(__file__).resolve().parent.parent.parent / "canonical"

FAILURE_DECISION = json.dumps(
    {
        "outcome": "failure",
        "reason": "broken",
        "feedback": "fix it",
        "violations": ["requirements_covered"],
    }
)

CHANGES_REQUESTED_REVIEW = """\
# Review

Needs work.

```review-verdict
verdict: changes_requested
reason: Missing error handling.
findings:
  - file: src/example.py
    instruction: Add error handling for missing input.
```
"""


class FakeSubprocess:
    """Stand-in for subprocess.run covering capabilities, git, and verification."""

    def __init__(self) -> None:
        # Exit codes returned (in order) for `make test`; 0 once exhausted.
        self.test_exit_codes: list[int] = []

    def __call__(self, argv, *args, **kwargs):
        result = MagicMock()
        result.returncode = 0
        result.stderr = ""
        result.stdout = ""

        text = argv if isinstance(argv, str) else " ".join(str(a) for a in argv)

        if "ls-files" in text:
            result.stdout = b"README.md\0"
        elif "jira.py" in text:
            result.stdout = "key: PROJ-1\nsummary: Test ticket\n"
        elif "git.py" in text:
            result.stdout = "On branch main\nNothing to commit\n"
        elif "github.py" in text:
            result.stdout = "PR_URL=https://github.com/test/test/pull/1\nPR_NUMBER=1\n"
        elif text == "make test" and self.test_exit_codes:
            result.returncode = self.test_exit_codes.pop(0)

        return result


@pytest.fixture
def project(tmp_path):
    reg = CanonicalRegistry.load(CANONICAL_DIR)
    writer = FileWriter(tmp_path)
    RuntimeAssembler().assemble(reg, writer)
    writer.finalize()
    return RuntimeProject.load(tmp_path)


@pytest.fixture
def task_project(project):
    """A project whose coder runs one invocation per plan task."""
    project.execution = replace(project.execution, implement_strategy="task")
    return project


@pytest.fixture
def fake_subprocess():
    fake = FakeSubprocess()
    with patch("subprocess.run", side_effect=fake):
        yield fake


def test_happy_path_reaches_done(project, fake_subprocess):
    backend = MockBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-1")
    assert state.status == "completed"
    assert state.current_state == "done"
    assert [h["state"] for h in state.history] == [
        "jira-ingest", "plan", "implement", "run-tests", "review", "submit",
    ]
    assert set(state.artifacts) == {"requirements.md", "plan.yaml", "review.md", "pr-description.md"}

    ops = [c["op"] for c in backend.calls]
    # One whole-plan coder pass; implement, review and submit need no supervisor call.
    assert ops.count("edit_repository") == 1
    assert "fix_repository" not in ops
    assert [c["state"] for c in backend.calls if c["op"] == "produce_structured"] == [
        "jira-ingest", "plan",
    ]


def test_retry_then_escalation(project, fake_subprocess):
    backend = MockBackend(
        decision_responder=lambda s: FAILURE_DECISION if s == "plan" else None,
    )
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-2")
    assert state.status == "escalated"
    assert state.current_state == "human-review"
    assert state.retry_counts == {"plan": 3}
    assert state.escalations[0]["state"] == "plan"
    assert [h["outcome"] for h in state.history] == ["success", "failure", "failure", "failure"]


def test_global_iteration_cap_forces_escalation(project, fake_subprocess):
    # Every state succeeds, so no per-state retry cap can trip. Only the
    # workflow-level max_total_iterations should stop the run.
    project.workflows["feature"] = replace(
        project.workflows["feature"],
        max_total_iterations=3,
        max_total_iterations_per_task=None,
    )

    state = WorkflowExecutor(project, MockBackend()).start("feature", "PROJ-5")
    assert state.status == "escalated"
    assert state.current_state == "human-review"
    assert state.total_iterations == 3
    assert state.retry_counts == {}
    assert "iteration cap" in state.escalations[-1]["reason"]


def test_effective_iteration_cap_scales_with_plan_size(project):
    workflow = project.workflows["feature"]
    policy = project.execution_policy
    assert effective_iteration_cap(workflow, policy, 0) == 10
    assert effective_iteration_cap(workflow, policy, 2) == 14
    assert effective_iteration_cap(workflow, policy, 30) == 70


def test_fixed_iteration_cap_ignores_plan_size(project):
    workflow = replace(project.workflows["feature"], max_total_iterations_per_task=None)
    assert effective_iteration_cap(workflow, project.execution_policy, 30) == 10


def test_plan_task_count_counts_tasks_and_tests(tmp_path):
    plan = tmp_path / "plan.yaml"
    plan.write_text(
        "tasks:\n  - id: T1\n    file_path: a.py\n"
        "tests:\n  - id: T2\n    file_path: test_a.py\n",
        encoding="utf-8",
    )
    assert plan_task_count(plan) == 2
    assert plan_task_count(tmp_path / "missing.yaml") == 0


def test_plan_task_count_tolerates_malformed_plan(tmp_path):
    plan = tmp_path / "plan.yaml"
    plan.write_text("tasks: [\n", encoding="utf-8")
    assert plan_task_count(plan) == 0


def test_malformed_supervisor_output_treated_as_failure(project, fake_subprocess):
    backend = MockBackend(decision_responder=lambda s: "not json")
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-3")
    # jira-ingest allows 2 attempts; both fail, so it escalates.
    assert state.status == "escalated"
    assert state.history[0]["outcome"] == "failure"
    assert state.retry_counts == {"jira-ingest": 2}


def test_failed_verification_routes_fix_back_to_implement(project, fake_subprocess):
    # First `make test` fails. The coder gets the failure as feedback on
    # re-entry and fixes it. The second verification passes.
    fake_subprocess.test_exit_codes = [1]
    backend = MockBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-6")
    assert state.status == "completed"
    assert state.retry_counts == {"implement-cycle": 1}
    assert [c["op"] for c in backend.calls].count("fix_repository") == 1
    assert [h["state"] for h in state.history] == [
        "jira-ingest", "plan", "implement", "run-tests",
        "implement", "run-tests", "review", "submit",
    ]


def test_verification_failing_twice_then_passes(project, fake_subprocess):
    fake_subprocess.test_exit_codes = [1, 1]
    backend = MockBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-7")
    assert state.status == "completed"
    assert state.retry_counts == {"implement-cycle": 2}
    assert [c["op"] for c in backend.calls].count("fix_repository") == 2
    assert [h["state"] for h in state.history].count("implement") == 3


def test_verification_budget_exhausted_escalates(project, fake_subprocess):
    # run-tests allows 3 attempts. Three failed verifications escalate.
    fake_subprocess.test_exit_codes = [1, 1, 1, 1, 1]
    backend = MockBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-9")
    assert state.status == "escalated"
    assert state.current_state == "human-review"
    assert state.retry_counts == {"implement-cycle": 5}
    assert state.escalations[-1]["state"] == "run-tests"
    assert "retry attempts exhausted" in state.escalations[-1]["reason"]


def test_review_changes_requested_routes_to_implement_then_rereviews(project, fake_subprocess):
    reviews = iter([CHANGES_REQUESTED_REVIEW])
    backend = MockBackend(
        artifact_responder=lambda name: next(reviews, None) if name == "review.md" else None,
    )
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-8")
    assert state.status == "completed"
    ops = [c["op"] for c in backend.calls]
    assert "remediate_review" not in ops
    # Review findings use the coder edit path: one whole-plan pass, then one
    # pass that addresses the finding.
    assert "fix_repository" not in ops
    assert ops.count("edit_repository") == 2
    assert state.retry_counts == {"implement-cycle": 1}
    assert [h["state"] for h in state.history].count("review") == 2


def test_malformed_review_artifact_reruns_review_not_implement(project, fake_subprocess):
    reviews = iter(["# Review\n\nNo verdict block here.\n"])
    backend = MockBackend(
        artifact_responder=lambda name: next(reviews, None) if name == "review.md" else None,
    )
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-10")
    assert state.status == "completed"
    assert [h["state"] for h in state.history if h["state"] in ("review", "implement")] == [
        "implement", "review", "review",
    ]
    assert [c["op"] for c in backend.calls].count("fix_repository") == 0
    assert state.retry_counts == {"review": 1}


def test_resume_continues_from_saved_state(project, fake_subprocess):
    sm = StateManager(project.core_dir)
    sm.create("PROJ-4", "feature", "implement")
    seeded = sm.load("PROJ-4")
    seeded.history = [
        {"timestamp": "t", "state": "jira-ingest", "attempt": 1, "outcome": "success", "notes": ""}
    ]
    seeded.artifacts = ["requirements.md", "plan.yaml"]
    sm.save("PROJ-4", seeded)

    artifacts = project.artifacts_dir("PROJ-4")
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "requirements.md").write_text("# Requirements\n", encoding="utf-8")
    (artifacts / "plan.yaml").write_text(DEFAULT_PLAN, encoding="utf-8")

    state = WorkflowExecutor(project, MockBackend()).resume("PROJ-4")
    assert [h["state"] for h in state.history] == ["jira-ingest", "implement", "run-tests", "review", "submit"]
    assert state.status == "completed"


class NoEditBackend(MockBackend):
    """Accepts edit and fix calls but leaves every file untouched."""

    def edit_repository(self, **kwargs):
        self.calls.append({"op": "edit_repository", "files": [str(p) for p in kwargs["edit_files"]]})

    def fix_repository(self, **kwargs):
        self.calls.append({"op": "fix_repository", "files": [str(p) for p in kwargs["edit_files"]]})


class FlakyBackend(MockBackend):
    """Raises a backend invocation error on the first coder call, then works."""

    def __init__(self) -> None:
        super().__init__()
        self.failures_left = 1

    def _maybe_fail(self) -> None:
        if self.failures_left:
            self.failures_left -= 1
            raise AgentInvocationError("copilot-cli timed out after 600s")

    def edit_repository(self, **kwargs):
        self._maybe_fail()
        return super().edit_repository(**kwargs)

    def fix_repository(self, **kwargs):
        self._maybe_fail()
        return super().fix_repository(**kwargs)


def test_empty_diff_counts_as_implement_failure_and_escalates(task_project, fake_subprocess):
    # implement allows 4 attempts (canonical max_attempts). All produce no change, so it escalates.
    backend = NoEditBackend()
    state = WorkflowExecutor(task_project, backend).start("feature", "PROJ-11")
    assert state.status == "escalated"
    assert state.current_state == "human-review"
    assert state.retry_counts == {"implement:T1": 4}
    implement_history = [h for h in state.history if h["state"] == "implement"]
    assert [h["outcome"] for h in implement_history] == ["failure"] * 4
    assert all("no changes" in h["notes"] for h in implement_history)
    assert "run-tests" not in [h["state"] for h in state.history]
    # After escalation, the feedback file still describes the latest failure.
    feedback = json.loads((task_project.context_dir("PROJ-11") / "implement-feedback.json").read_text())
    assert feedback["attempt"] == 4
    assert feedback["source"] == "empty-diff"
    assert feedback["resume_from"] == "T1"
    assert "made no changes" in feedback["reason"]


def test_backend_error_counts_as_implement_failure_then_recovers(task_project, fake_subprocess):
    backend = FlakyBackend()
    state = WorkflowExecutor(task_project, backend).start("feature", "PROJ-12")
    assert state.status == "completed"
    assert state.retry_counts == {"implement:T1": 1}
    failed = [h for h in state.history if h["state"] == "implement" and h["outcome"] == "failure"]
    assert len(failed) == 1
    assert "coder backend call failed" in failed[0]["notes"]
    assert "timed out" in failed[0]["notes"]
    # Backend failures retry through the coder edit path, not the test-repair mode.
    assert "fix_repository" not in [c["op"] for c in backend.calls]


class SecondTaskNoOpBackend(MockBackend):
    """The second edit call of the first attempt changes nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.edit_calls = 0

    def edit_repository(self, **kwargs):
        self.edit_calls += 1
        if self.edit_calls == 2:
            self.calls.append({"op": "edit_repository", "files": [str(p) for p in kwargs["edit_files"]]})
            return
        return super().edit_repository(**kwargs)


def test_task_without_change_fails_attempt_at_that_task(task_project, fake_subprocess):
    backend = SecondTaskNoOpBackend()
    state = WorkflowExecutor(task_project, backend).start("feature", "PROJ-13")
    assert state.status == "completed"
    assert state.retry_counts == {"implement:TEST1": 1}
    # Attempt 2 resumes at TEST1. T1's edit from attempt 1 is kept and not re-run.
    assert backend.edit_calls == 3
    edited = [c["files"][0] for c in backend.calls if c["op"] == "edit_repository"]
    assert edited[0] != edited[1]
    assert edited[2] == edited[1]


class SecondTaskFailsOnceBackend(MockBackend):
    """The second task's first edit call raises a backend error."""

    def __init__(self) -> None:
        super().__init__()
        self.edit_calls = 0

    def edit_repository(self, **kwargs):
        self.edit_calls += 1
        if self.edit_calls == 2:
            raise AgentInvocationError("copilot-cli timed out after 600s")
        return super().edit_repository(**kwargs)


def test_backend_error_resumes_at_failed_task(task_project, fake_subprocess):
    backend = SecondTaskFailsOnceBackend()
    state = WorkflowExecutor(task_project, backend).start("feature", "PROJ-14")
    assert state.status == "completed"
    assert state.retry_counts == {"implement:TEST1": 1}
    # Attempt 1 made two calls (T1, then TEST1 failing). Attempt 2 made one call, for TEST1 only.
    assert backend.edit_calls == 3
    edited = [c["files"][0] for c in backend.calls if c["op"] == "edit_repository"]
    assert len(edited) == 2 and edited[0] != edited[1]


class FailsAtCallsBackend(MockBackend):
    """Raises a backend error on the given edit call numbers (1-based)."""

    def __init__(self, fail_on: set[int]) -> None:
        super().__init__()
        self.fail_on = fail_on
        self.edit_calls = 0

    def edit_repository(self, **kwargs):
        self.edit_calls += 1
        if self.edit_calls in self.fail_on:
            raise AgentInvocationError("copilot-cli timed out after 600s")
        return super().edit_repository(**kwargs)


def test_each_task_has_its_own_attempt_budget(task_project, fake_subprocess):
    # Call 1 is T1 and fails. Attempt 2 resumes at T1 (call 2 succeeds), then TEST1
    # fails (call 3). Attempt 3 resumes at TEST1 (call 4 succeeds). Each task fails
    # once, so neither uses the other's budget and the run completes.
    backend = FailsAtCallsBackend(fail_on={1, 3})
    state = WorkflowExecutor(task_project, backend).start("feature", "PROJ-16")
    assert state.status == "completed"
    assert state.retry_counts == {"implement:T1": 1, "implement:TEST1": 1}


class NoFixBackend(MockBackend):
    """Accepts repair calls but never changes a file."""

    def fix_repository(self, **kwargs):
        self.calls.append({"op": "fix_repository", "files": [str(p) for p in kwargs["edit_files"]]})


def test_failed_repair_keeps_verification_feedback(project, fake_subprocess):
    # Tests fail on every run, and repair never changes anything. Tasks run once,
    # then every retry stays a repair so the verification details are kept.
    fake_subprocess.test_exit_codes = [1] * 10
    backend = NoFixBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-15")
    assert state.status == "escalated"
    assert state.retry_counts["implement"] == 4
    ops = [c["op"] for c in backend.calls]
    assert ops.count("edit_repository") == 1
    assert ops.count("fix_repository") == 4
    feedback = json.loads((project.context_dir("PROJ-15") / "implement-feedback.json").read_text())
    assert feedback["source"] == "verification"
    assert "The repair made no changes." in feedback["reason"]
    assert "Tests failed" in feedback["reason"]


REVIEW_WITH_FINDING = """\
# Review

Needs work.

```review-verdict
verdict: changes_requested
reason: Missing error handling.
findings:
  - file: src/example.py
    instruction: Add error handling for missing input.
```
"""


def test_addressed_finding_is_archived_and_closed(project, fake_subprocess):
    reviews = iter([REVIEW_WITH_FINDING])
    backend = MockBackend(
        artifact_responder=lambda name: next(reviews, None) if name == "review.md" else None,
    )
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-17")

    assert state.status == "completed"
    assert state.open_findings == []
    archived = sorted((project.context_dir("PROJ-17") / "archive").glob("implement-findings-*.json"))
    assert len(archived) == 1
    finding = json.loads(archived[0].read_text())["findings"][0]
    assert finding["file"] == "src/example.py"
    assert finding["status"] == "addressed"


def test_failing_tests_reopen_a_finding_until_the_repair_fixes_it(project, fake_subprocess):
    # Tests pass on the first run, fail after the review fix, then pass again.
    fake_subprocess.test_exit_codes = [0, 1, 0]
    reviews = iter([REVIEW_WITH_FINDING])
    backend = MockBackend(
        artifact_responder=lambda name: next(reviews, None) if name == "review.md" else None,
    )
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-18")

    assert state.status == "completed"
    assert [c["op"] for c in backend.calls].count("fix_repository") == 1
    archived = sorted((project.context_dir("PROJ-18") / "archive").glob("implement-findings-*.json"))
    assert json.loads(archived[0].read_text())["findings"][0]["status"] == "addressed"


def test_plan_mode_untouched_tasks_fail_the_attempt(project, fake_subprocess):
    # Whole-plan pass that changes nothing: every task is reported untouched,
    # retries re-run the whole plan, and one implement counter is used.
    backend = NoEditBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-20")
    assert state.status == "escalated"
    assert state.retry_counts == {"implement": 4}
    feedback = json.loads((project.context_dir("PROJ-20") / "implement-feedback.json").read_text())
    assert feedback["source"] == "untouched-tasks"
    assert "T1" in feedback["reason"] and "TEST1" in feedback["reason"]
    assert feedback["resume_from"] is None
    edits = [c for c in backend.calls if c["op"] == "edit_repository"]
    assert len(edits) == 4
    assert all(len(c["files"]) == 2 for c in edits)


class PartialPlanBackend(MockBackend):
    """Implements only the first plan file on its first pass."""

    def __init__(self) -> None:
        super().__init__()
        self.passes = 0

    def edit_repository(self, **kwargs):
        self.passes += 1
        files = kwargs["edit_files"]
        if self.passes == 1:
            kwargs = {**kwargs, "edit_files": files[:1]}
        return super().edit_repository(**kwargs)


def test_plan_mode_retry_reports_only_untouched_task(project, fake_subprocess):
    backend = PartialPlanBackend()
    state = WorkflowExecutor(project, backend).start("feature", "PROJ-21")
    assert state.status == "completed"
    assert state.retry_counts == {"implement": 1}
    failed = [h for h in state.history if h["state"] == "implement" and h["outcome"] == "failure"]
    assert len(failed) == 1
    assert "TEST1" in failed[0]["notes"] and "T1," not in failed[0]["notes"]


class OutOfScopeBackend(MockBackend):
    """Also writes a file outside the plan on every edit."""

    def edit_repository(self, **kwargs):
        (kwargs["repo_root"] / "stray.txt").write_text("stray\n", encoding="utf-8")
        return super().edit_repository(**kwargs)


def test_plan_mode_reverts_out_of_scope_edits(project, fake_subprocess):
    rejected = ScopeDecision(rejected={"stray.txt": "protected path"})
    with patch("runtime.workflow.worker_invoker.settle_scope", return_value=rejected) as settle:
        state = WorkflowExecutor(project, OutOfScopeBackend()).start("feature", "PROJ-22")
    assert settle.called
    implement = [h for h in state.history if h["state"] == "implement"]
    assert implement[0]["outcome"] == "failure"
    assert "stray.txt (protected path)" in implement[0]["notes"]


class EditsOnceBackend(MockBackend):
    """Implements the plan on the first pass; later passes find nothing to do."""

    def __init__(self) -> None:
        super().__init__()
        self.passes = 0

    def edit_repository(self, **kwargs):
        self.passes += 1
        if self.passes == 1:
            return super().edit_repository(**kwargs)
        self.calls.append({"op": "edit_repository", "files": [str(p) for p in kwargs["edit_files"]]})


def test_retry_after_out_of_scope_failure_keeps_the_finished_work(project, fake_subprocess):
    # Attempt 1 finishes the plan but also changes a file that gets reverted. The
    # planned edits stay, so attempt 2 has nothing to change and must not fail.
    decisions = iter([ScopeDecision(rejected={"stray.txt": "protected path"})])
    with patch(
        "runtime.workflow.worker_invoker.settle_scope",
        side_effect=lambda *args, **kwargs: next(decisions, ScopeDecision()),
    ):
        state = WorkflowExecutor(project, EditsOnceBackend()).start("feature", "PROJ-23")

    assert state.status == "completed"
    assert state.retry_counts == {"implement": 1}
    implement = [h["outcome"] for h in state.history if h["state"] == "implement"]
    assert implement == ["failure", "success"]


# ----------------------------------------------------------------------
# Step protocol (jira2pr next / record)
# ----------------------------------------------------------------------


def _record_supervised(executor, key, outcome="success"):
    assert executor.record(key)["outcome"] == "pending-evaluation"
    evaluate = executor.next_action(key)
    assert evaluate["action"] == "evaluate"
    assert evaluate["agent"] == "supervisor"
    Path(evaluate["decision_file"]).write_text(
        json.dumps({"outcome": outcome, "reason": "r", "feedback": "", "violations": []}),
        encoding="utf-8",
    )
    return executor.record(key)


def test_step_protocol_round_trip(project, fake_subprocess):
    from runtime.backends.mock import DEFAULT_REQUIREMENTS, DEFAULT_REVIEW

    key = "PROJ-30"
    executor = WorkflowExecutor(project, MockBackend())
    executor.create("feature", key)

    action = executor.next_action(key)
    assert action["action"] == "invoke" and action["agent"] == "jira-reader"
    assert "validate-artifact" in action["message"]
    # Asking again before record returns the same step without a new visit.
    assert executor.next_action(key)["attempt"] == action["attempt"] == 1
    Path(action["output_file"]).write_text(DEFAULT_REQUIREMENTS, encoding="utf-8")
    assert _record_supervised(executor, key)["next_state"] == "plan"

    action = executor.next_action(key)
    assert action["agent"] == "planner"
    Path(action["output_file"]).write_text(DEFAULT_PLAN, encoding="utf-8")
    assert _record_supervised(executor, key)["next_state"] == "implement"

    action = executor.next_action(key)
    assert action["agent"] == "coder"
    assert len(action["write_scope"]) == 2
    assert "T1" in action["message"] and "TEST1" in action["message"]
    for path in action["write_scope"]:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text("# implemented\n", encoding="utf-8")
    assert executor.record(key)["next_state"] == "run-tests"

    assert executor.next_action(key)["action"] == "record"
    assert executor.record(key)["next_state"] == "review"

    action = executor.next_action(key)
    assert action["agent"] == "reviewer"
    Path(action["output_file"]).write_text(DEFAULT_REVIEW, encoding="utf-8")
    assert executor.record(key)["next_state"] == "submit"

    state = StateManager(project.core_dir).load(key)
    assert state.total_iterations == 5
    assert [h["state"] for h in state.history] == ["jira-ingest", "plan", "implement", "run-tests", "review"]


def test_step_protocol_reports_invalid_external_output(project, fake_subprocess):
    key = "PROJ-31"
    executor = WorkflowExecutor(project, MockBackend())
    executor.create("feature", key)

    with pytest.raises(Exception, match="Run `jira2pr next PROJ-31` first"):
        executor.record(key)

    action = executor.next_action(key)
    Path(action["output_file"]).write_text("Here you go!\n\nno headings\n", encoding="utf-8")
    result = executor.record(key)
    assert result["outcome"] == "invalid_output"
    assert result["next_state"] == "jira-ingest"

    retry = executor.next_action(key)
    assert retry["attempt"] == 2
    assert "A previous attempt was rejected" in retry["message"]


def test_step_protocol_flags_untouched_plan_tasks(project, fake_subprocess):
    key = "PROJ-32"
    sm = StateManager(project.core_dir)
    sm.create(key, "feature", "implement")
    artifacts = project.artifacts_dir(key)
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "plan.yaml").write_text(DEFAULT_PLAN, encoding="utf-8")

    executor = WorkflowExecutor(project, MockBackend())
    action = executor.next_action(key)
    first = Path(action["write_scope"][0])
    first.parent.mkdir(parents=True, exist_ok=True)
    first.write_text("# only the first task\n", encoding="utf-8")

    result = executor.record(key)
    assert result["outcome"] == "failure"
    assert "TEST1" in result["reason"]
    assert result["next_state"] == "implement"


# ----------------------------------------------------------------------
# Plan approval gate
# ----------------------------------------------------------------------


def _requirements_backend(approval_line: str | None) -> MockBackend:
    metadata = f"\n## Ticket Metadata\n\n{approval_line}\n" if approval_line else ""
    text = f"# Requirements\n{metadata}\n## Requirements\n\n- Add an example module.\n"
    return MockBackend(artifact_responder=lambda name: text if name == "requirements.md" else None)


def test_plan_approval_pauses_then_approve_and_resume_completes(project, fake_subprocess):
    backend = _requirements_backend("- **Plan Approval Required:** Yes")
    executor = WorkflowExecutor(project, backend)

    state = executor.start("feature", "PROJ-40")
    assert state.status == "awaiting_approval"
    assert state.current_state == "implement"
    assert [h["state"] for h in state.history] == ["jira-ingest", "plan"]
    assert "edit_repository" not in [c["op"] for c in backend.calls]

    # Resuming without approving must not continue.
    assert executor.resume("PROJ-40").status == "awaiting_approval"

    executor.approve("PROJ-40", approver="alice")
    state = executor.resume("PROJ-40")
    assert state.status == "completed"
    assert state.metadata["approval"]["approved_by"] == "alice"
    assert "plan-approval" in [h["state"] for h in state.history]


def test_plan_approval_required_when_field_is_missing(project, fake_subprocess):
    state = WorkflowExecutor(project, _requirements_backend(None)).start("feature", "PROJ-41")
    assert state.status == "awaiting_approval"


def test_plan_approval_not_required_is_recorded(project, fake_subprocess):
    state = WorkflowExecutor(project, _requirements_backend("- Plan approval required: No")).start(
        "feature", "PROJ-42"
    )
    assert state.status == "completed"
    assert state.metadata["approval"]["mode"] == "not_required"


def test_auto_approve_skips_the_pause_and_is_recorded(project, fake_subprocess):
    executor = WorkflowExecutor(
        project, _requirements_backend("- Plan approval required: Yes"), auto_approve=True
    )
    state = executor.start("feature", "PROJ-43")
    assert state.status == "completed"
    assert state.metadata["approval"]["mode"] == "auto"


def test_plan_rejection_returns_to_plan_with_feedback(project, fake_subprocess):
    backend = _requirements_backend("- Plan approval required: Yes")
    executor = WorkflowExecutor(project, backend)
    executor.start("feature", "PROJ-44")

    with pytest.raises(ApprovalError):
        executor.reject("PROJ-44", "  ")

    state = executor.reject("PROJ-44", "Also cover the CLI.")
    assert state.status == "active"
    assert state.current_state == "plan"
    assert state.retry_counts == {}
    feedback = feedback_path(project.context_dir("PROJ-44"), "plan").read_text(encoding="utf-8")
    assert "Also cover the CLI." in feedback

    state = executor.resume("PROJ-44")
    assert state.status == "awaiting_approval"
    assert [h["state"] for h in state.history].count("plan") == 2


def test_approve_requires_a_pending_approval(project, fake_subprocess):
    executor = WorkflowExecutor(project, MockBackend())
    executor.create("feature", "PROJ-45")
    with pytest.raises(ApprovalError):
        executor.approve("PROJ-45")


def test_edited_plan_needs_approval_again(project, fake_subprocess):
    executor = WorkflowExecutor(project, _requirements_backend("- Plan approval required: Yes"))
    executor.start("feature", "PROJ-46")
    executor.approve("PROJ-46")

    plan = project.artifacts_dir("PROJ-46") / "plan.yaml"
    plan.write_text(plan.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8")

    state = executor.resume("PROJ-46")
    assert state.status == "awaiting_approval"
    assert "changed after it was approved" in state.metadata["approval"]["reason"]


def test_step_protocol_returns_await_approval(project, fake_subprocess):
    key = "PROJ-47"
    executor = WorkflowExecutor(project, _requirements_backend("- Plan approval required: Yes"))
    executor.start("feature", key)

    action = executor.next_action(key)
    assert action["action"] == "await_approval"
    assert action["artifact"].endswith("plan.yaml")
    assert executor.next_action(key)["action"] == "await_approval"

    executor.approve(key)
    assert executor.next_action(key)["action"] != "await_approval"

"""Deterministic checks of an implementation against its plan.

The same checks run in every execution mode:

- the Python executor's ``run-tests`` state,
- ``jira2pr verify-implementation`` (coder self-check, IDE orchestrators),
- ``jira2pr record`` for an externally run ``implement`` step.

Checks:

1. **Unplanned changes.** Files changed outside plan.yaml are recorded for the
   reviewer (see ``deviations.py``). They do not fail the check. Only protected
   paths are reverted, silently.
2. **Plan tasks with no change.** A plan task whose file is unchanged is listed
   for the reviewer. It does not fail the check, because plan.yaml is guidance.
3. **Tests and lint.** The configured commands run and their output is
   saved as evidence (see ``evidence.py``). Only these can fail verification.

The baseline is written once per ticket, at the first ``implement`` visit,
so the untouched-task check compares against the original repository.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from runtime.drivers.config import ScopeSettings
from runtime.logging_config import get_logger
from runtime.workflow.deviations import (
    active_deviations,
    authorized_files,
    keep_working_tree_changes,
    write_unplanned_report,
)
from runtime.workflow.evidence import (
    ImplementationEvidence,
    collect_implementation_evidence,
)
from runtime.workflow.loader import RuntimeProject
from runtime.workflow.task_scope import changed_paths

logger = get_logger("workflow.verification")

BASELINE_FILENAME = "implement-baseline.json"


@dataclass(frozen=True)
class PlanEntry:
    id: str
    file_path: str
    edit_mode: str
    instructions: str = ""


@dataclass
class VerificationReport:
    # Plan task IDs whose file is unchanged. Listed for the reviewer, never a failure.
    untouched_tasks: list[str] = field(default_factory=list)
    evidence: ImplementationEvidence | None = None
    # Changes outside plan.yaml, recorded for the reviewer: path -> {"kind": ...}.
    unplanned: dict[str, dict] = field(default_factory=dict)
    # Protected paths that were reverted, with the reason.
    reverted: dict[str, str] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.evidence is None or self.evidence.verification_passed

    def reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.evidence is not None:
            if not self.evidence.tests_passed:
                reasons.append(f"Tests failed; see {self.evidence.test_results_path}")
            if not self.evidence.lint_passed:
                reasons.append(f"Lint failed; see {self.evidence.lint_results_path}")
        return reasons

    def to_dict(self) -> dict:
        data: dict = {
            "passed": self.passed,
            "unplanned": sorted(self.unplanned),
            "reverted": sorted(self.reverted),
            "untouched_tasks": self.untouched_tasks,
            "reasons": self.reasons(),
        }
        if self.evidence is not None:
            data["tests_passed"] = self.evidence.tests_passed
            data["lint_passed"] = self.evidence.lint_passed
            data["evidence"] = [str(path) for path in self.evidence.files()]
        return data


def load_plan_entries(plan_path: Path) -> list[PlanEntry]:
    """Return every task and test entry from plan.yaml in plan order."""

    data = yaml.safe_load(plan_path.read_text(encoding="utf-8")) or {}
    return [
        PlanEntry(
            id=str(raw["id"]).strip(),
            file_path=str(raw["file_path"]).strip().removeprefix("./"),
            edit_mode=str(raw["edit_mode"]),
            instructions=str(raw.get("instructions") or "").strip(),
        )
        for section in ("tasks", "tests")
        for raw in data.get(section) or []
        if isinstance(raw, dict)
    ]


def baseline_path(context_dir: Path) -> Path:
    return context_dir / BASELINE_FILENAME


def ensure_baseline(
    *,
    context_dir: Path,
    repo_root: Path,
    plan_path: Path,
) -> Path:
    """Record the pre-implementation repository state once per ticket."""

    path = baseline_path(context_dir)
    if path.is_file():
        return path

    repo_root = repo_root.resolve()
    entries = load_plan_entries(plan_path)
    data = {
        "dirty": sorted(changed_paths(repo_root)),
        "files": {
            entry.file_path: file_digest(repo_root / entry.file_path)
            for entry in entries
        },
    }

    context_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    logger.info("Implementation baseline written: %s", path)
    return path


def unchanged_plan_tasks(*, context_dir: Path, repo_root: Path, plan_path: Path) -> list[dict[str, str]]:
    """Return plan tasks whose file is unchanged since the baseline (read-only).

    Each item has ``id``, ``file_path`` and ``instructions``. These are not
    failures: the reviewer checks whether the task's condition really holds.
    """

    repo_root = repo_root.resolve()
    baseline = _read_baseline(context_dir)
    before = baseline.get("files", {}) if baseline else None
    return [
        {"id": entry.id, "file_path": entry.file_path, "instructions": entry.instructions}
        for entry in load_plan_entries(plan_path)
        if not _task_touched(entry, repo_root, before)
    ]


def check_scope(
    *,
    context_dir: Path,
    repo_root: Path,
    plan_path: Path,
    settings: ScopeSettings,
    state_name: str,
) -> VerificationReport:
    """Settle changes outside the plan and list plan tasks with no change (no commands).

    Protected paths are reverted. Every other change outside the plan is
    recorded for the reviewer. Nothing here fails the attempt.
    """

    repo_root = repo_root.resolve()
    baseline = _read_baseline(context_dir)
    ignored = set(baseline.get("dirty", [])) if baseline else set()
    plan_files = {entry.file_path for entry in load_plan_entries(plan_path)}

    decision = keep_working_tree_changes(
        repo_root=repo_root,
        plan_files=plan_files,
        ignored=ignored,
        context_dir=context_dir,
        state_name=state_name,
        settings=settings,
    )
    untouched = unchanged_plan_tasks(
        context_dir=context_dir,
        repo_root=repo_root,
        plan_path=plan_path,
    )

    return VerificationReport(
        untouched_tasks=[task["id"] for task in untouched],
        unplanned=active_deviations(context_dir, repo_root),
        reverted=decision.rejected,
    )


def verify_implementation(
    project: RuntimeProject,
    ticket_key: str,
    *,
    run_commands: bool = True,
) -> VerificationReport:
    """Run every deterministic implementation check for a ticket.

    Only the test and lint commands can fail the report. Changes outside the
    plan and plan tasks with no change are written to ``unplanned-changes.md``
    for the reviewer.
    """

    repo_root = project.core_dir.parent.resolve()
    plan_path = project.artifacts_dir(ticket_key) / "plan.yaml"
    context_dir = project.context_dir(ticket_key)

    if not plan_path.is_file():
        raise FileNotFoundError(f"plan.yaml not found: {plan_path}")

    report = check_scope(
        context_dir=context_dir,
        repo_root=repo_root,
        plan_path=plan_path,
        settings=project.execution.scope,
        state_name="run-tests",
    )
    write_unplanned_report(
        context_dir=context_dir,
        repo_root=repo_root,
        skipped_tasks=unchanged_plan_tasks(
            context_dir=context_dir,
            repo_root=repo_root,
            plan_path=plan_path,
        ),
    )

    if run_commands:
        verification = project.verification_config()
        report.evidence = collect_implementation_evidence(
            project=project,
            ticket_key=ticket_key,
            # Lockfile diffs are large and generated, so they stay out of the evidence.
            changed_files=authorized_files(
                plan_path=plan_path,
                context_dir=context_dir,
                repo_root=repo_root,
                include_lockfiles=False,
            ),
            test_command=verification.get("test_command", ""),
            lint_command=verification.get("lint_command", ""),
            lint_fix_command=verification.get("lint_fix_command", ""),
        )

    logger.info(
        "Implementation verification: unplanned=%d untouched=%s passed=%s",
        len(report.unplanned),
        report.untouched_tasks or "none",
        report.passed,
    )
    return report


def _read_baseline(context_dir: Path) -> dict | None:
    path = baseline_path(context_dir)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _task_touched(
    entry: PlanEntry,
    repo_root: Path,
    before: dict | None,
) -> bool:
    target = repo_root / entry.file_path

    if entry.edit_mode == "create":
        return target.is_file()

    if entry.edit_mode == "delete":
        return not target.exists()

    if before is not None and entry.file_path in before:
        return file_digest(target) != before[entry.file_path]

    # No baseline: compare against git HEAD.
    result = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--quiet", "HEAD", "--", entry.file_path],
        capture_output=True,
        check=False,
    )
    return result.returncode != 0


def file_digest(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()

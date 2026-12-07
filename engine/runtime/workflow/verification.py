"""Deterministic checks of an implementation against its plan.

The same checks run in every execution mode:

- the Python executor's ``run-tests`` state,
- ``jira2pr verify-implementation`` (coder self-check, IDE orchestrators),
- ``jira2pr record`` for an externally run ``implement`` step.

Checks:

1. **Scope.** Files changed since the implementation baseline must be plan
   ``file_path`` targets. Files that were already dirty when implementation
   started, and anything under ``.jira2pr/``, are ignored.
2. **Untouched tasks.** Every plan task must have changed its file relative
   to the baseline: ``create`` targets exist, ``delete`` targets are gone,
   and ``modify`` targets differ.
3. **Tests and lint.** The configured commands run and their output is
   saved as evidence (see ``evidence.py``).

The baseline is written once per ticket, at the first ``implement`` visit,
so retries and review cycles are judged against the original repository.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from runtime.logging_config import get_logger
from runtime.workflow.evidence import (
    ImplementationEvidence,
    collect_implementation_evidence,
    planned_changed_files,
)
from runtime.workflow.loader import RuntimeProject
from runtime.workflow.task_scope import changed_paths

logger = get_logger("workflow.verification")

BASELINE_FILENAME = "implement-baseline.json"
IGNORED_PREFIXES = (".jira2pr/",)


@dataclass(frozen=True)
class PlanEntry:
    id: str
    file_path: str
    edit_mode: str


@dataclass
class VerificationReport:
    out_of_scope: list[str] = field(default_factory=list)
    untouched_tasks: list[str] = field(default_factory=list)
    evidence: ImplementationEvidence | None = None

    @property
    def scope_passed(self) -> bool:
        return not self.out_of_scope and not self.untouched_tasks

    @property
    def passed(self) -> bool:
        return self.scope_passed and (
            self.evidence is None or self.evidence.verification_passed
        )

    def reasons(self) -> list[str]:
        reasons: list[str] = []
        if self.out_of_scope:
            reasons.append(
                "Files outside plan.yaml were changed: "
                + ", ".join(self.out_of_scope)
            )
        if self.untouched_tasks:
            reasons.append(
                "Plan tasks made no change to their file: "
                + ", ".join(self.untouched_tasks)
            )
        if self.evidence is not None:
            if not self.evidence.tests_passed:
                reasons.append(f"Tests failed; see {self.evidence.test_results_path}")
            if not self.evidence.lint_passed:
                reasons.append(f"Lint failed; see {self.evidence.lint_results_path}")
        return reasons

    def to_dict(self) -> dict:
        data: dict = {
            "passed": self.passed,
            "out_of_scope": self.out_of_scope,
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


def check_scope(
    *,
    context_dir: Path,
    repo_root: Path,
    plan_path: Path,
) -> VerificationReport:
    """Run the scope and untouched-task checks (no commands)."""

    repo_root = repo_root.resolve()
    entries = load_plan_entries(plan_path)
    baseline = _read_baseline(context_dir)

    allowed = {entry.file_path for entry in entries}
    ignored = set(baseline.get("dirty", [])) if baseline else set()

    out_of_scope = sorted(
        rel
        for rel in changed_paths(repo_root)
        if rel not in allowed
        and rel not in ignored
        and not rel.startswith(IGNORED_PREFIXES)
    )

    before = baseline.get("files", {}) if baseline else None
    untouched = [
        entry.id
        for entry in entries
        if not _task_touched(entry, repo_root, before)
    ]

    return VerificationReport(out_of_scope=out_of_scope, untouched_tasks=untouched)


def verify_implementation(
    project: RuntimeProject,
    ticket_key: str,
    *,
    run_commands: bool = True,
) -> VerificationReport:
    """Run every deterministic implementation check for a ticket."""

    repo_root = project.core_dir.parent.resolve()
    plan_path = project.artifacts_dir(ticket_key) / "plan.yaml"

    if not plan_path.is_file():
        raise FileNotFoundError(f"plan.yaml not found: {plan_path}")

    report = check_scope(
        context_dir=project.context_dir(ticket_key),
        repo_root=repo_root,
        plan_path=plan_path,
    )

    if run_commands:
        verification = project.verification_config()
        report.evidence = collect_implementation_evidence(
            project=project,
            ticket_key=ticket_key,
            changed_files=planned_changed_files(
                plan_path=plan_path,
                repo_root=repo_root,
            ),
            test_command=verification.get("test_command", ""),
            lint_command=verification.get("lint_command", ""),
            lint_fix_command=verification.get("lint_fix_command", ""),
        )

    logger.info(
        "Implementation verification: scope=%s untouched=%s passed=%s",
        "PASS" if not report.out_of_scope else "FAIL",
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

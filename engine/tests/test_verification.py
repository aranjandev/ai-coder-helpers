"""Tests for the deterministic plan-scope checks (runtime.workflow.verification)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from runtime.drivers.config import ScopeSettings
from runtime.workflow.verification import check_scope, ensure_baseline

PLAN = """\
version: 1
tasks:
  - id: T1
    file_path: src/app.py
    edit_mode: modify
    instructions: x
    dependencies: []
  - id: T2
    file_path: src/new.py
    edit_mode: create
    instructions: x
    dependencies: []
tests:
  - id: TEST1
    file_path: tests/test_app.py
    edit_mode: create
    instructions: x
    verifies: [a]
    dependencies: [T1]
"""


def _repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src/app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "README.md").write_text("# r\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=root,
        check=True,
    )
    (root / "notes.txt").write_text("pre-existing dirty file\n", encoding="utf-8")
    plan = tmp_path / "plan.yaml"
    plan.write_text(PLAN, encoding="utf-8")
    context = tmp_path / "context"
    ensure_baseline(context_dir=context, repo_root=root, plan_path=plan)
    return root, plan, context


def test_untouched_tasks_are_listed_and_unplanned_changes_do_not_fail(tmp_path):
    root, plan, context = _repo(tmp_path)
    (root / "src/new.py").write_text("y = 2\n", encoding="utf-8")
    (root / "README.md").write_text("# changed\n", encoding="utf-8")

    report = check_scope(
        context_dir=context, repo_root=root, plan_path=plan, settings=ScopeSettings(), state_name="run-tests"
    )

    assert report.untouched_tasks == ["T1", "TEST1"]
    # notes.txt was dirty before implementation started, so it belongs to the developer.
    assert report.unplanned.keys() == {"README.md"}
    assert report.unplanned["README.md"]["kind"] == "unplanned"
    assert report.reverted == {}
    assert report.passed


def test_complete_implementation_has_nothing_to_report(tmp_path):
    root, plan, context = _repo(tmp_path)
    (root / "src/app.py").write_text("x = 2\n", encoding="utf-8")
    (root / "src/new.py").write_text("y = 2\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests/test_app.py").write_text("def test(): pass\n", encoding="utf-8")
    (root / ".jira2pr").mkdir()
    (root / ".jira2pr/state.yaml").write_text("x\n", encoding="utf-8")

    report = check_scope(
        context_dir=context, repo_root=root, plan_path=plan, settings=ScopeSettings(), state_name="run-tests"
    )

    assert report.passed
    assert report.untouched_tasks == []
    assert report.unplanned == {}
    assert report.to_dict()["reasons"] == []


def test_baseline_is_written_once(tmp_path):
    root, plan, context = _repo(tmp_path)
    baseline = context / "implement-baseline.json"
    before = baseline.read_text()
    (root / "src/app.py").write_text("x = 3\n", encoding="utf-8")
    ensure_baseline(context_dir=context, repo_root=root, plan_path=plan)
    assert baseline.read_text() == before


def test_unplanned_changes_are_recorded_and_protected_paths_reverted(tmp_path):
    root, plan, context = _repo(tmp_path)
    (root / "src/app.py").write_text("x = 2\n", encoding="utf-8")
    (root / "src/helper.py").write_text("h = 1\n", encoding="utf-8")
    (root / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (root / "README.md").unlink()

    report = check_scope(
        context_dir=context, repo_root=root, plan_path=plan, settings=ScopeSettings(), state_name="run-tests"
    )

    assert {path: entry["kind"] for path, entry in report.unplanned.items()} == {
        "README.md": "deleted",
        "src/helper.py": "unplanned",
    }
    assert report.reverted == {".env": "protected path"}
    assert not (root / ".env").exists()
    assert report.passed
    assert report.untouched_tasks == ["T2", "TEST1"]

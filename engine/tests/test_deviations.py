"""Deviation policy for coder changes outside plan.yaml, against a real git tree."""

import json
import subprocess
from pathlib import Path

import pytest
from runtime.drivers.config import ScopeSettings
from runtime.workflow.deviations import (
    authorized_files,
    is_protected,
    keep_working_tree_changes,
    settle_scope,
    write_unplanned_report,
)
from runtime.workflow.task_scope import capture_scope

PLAN = """\
version: 1
tasks:
  - id: T1
    file_path: pyproject.toml
    edit_mode: modify
    instructions: x
    dependencies: []
tests: []
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        capture_output=True,
        check=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (root / "keep.py").write_text("k = 1\n", encoding="utf-8")
    (root / ".github/workflows").mkdir(parents=True)
    (root / ".github/workflows/ci.yml").write_text("on: push\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return root


def _settle(repo: Path, context: Path, snapshot, plan_files: set[str] | None = None):
    return settle_scope(
        snapshot,
        allowed={repo / "pyproject.toml"},
        plan_files=plan_files or {"pyproject.toml"},
        context_dir=context,
        state_name="implement",
        settings=ScopeSettings(),
    )


def test_changes_outside_the_plan_are_recorded_not_rejected(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "pyproject.toml").write_text("[project]\nname = 'y'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("lock\n", encoding="utf-8")
    (repo / "helper.py").write_text("h = 1\n", encoding="utf-8")
    for index in range(5):
        (repo / f"extra_{index}.py").write_text("x = 1\n", encoding="utf-8")

    decision = _settle(repo, context, snapshot)

    assert decision.rejected == {}
    assert decision.kept["uv.lock"] == {"kind": "lockfile", "manifest": "pyproject.toml"}
    assert decision.kept["helper.py"] == {"kind": "unplanned"}
    assert len(decision.kept) == 7
    assert (repo / "uv.lock").is_file() and (repo / "helper.py").is_file()
    recorded = json.loads((context / "deviations.json").read_text())["files"]
    assert len(recorded) == 7


def test_protected_paths_and_symlinks_out_of_repo_are_reverted_silently(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    snapshot = capture_scope(repo)
    (repo / "keep.py").unlink()
    (repo / ".github/workflows/ci.yml").write_text("on: pull_request\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (repo / "link.py").symlink_to(outside)

    decision = _settle(repo, context, snapshot)

    assert decision.rejected == {
        ".env": "protected path",
        ".github/workflows/ci.yml": "protected path",
        "link.py": "symlink points outside the repository",
    }
    assert decision.kept == {"keep.py": {"kind": "deleted"}}
    assert (repo / "keep.py").exists() is False
    assert (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8") == "on: push\n"
    assert not (repo / ".env").exists() and not (repo / "link.py").exists()
    assert outside.read_text(encoding="utf-8") == "secret\n"


def test_other_plan_files_are_planned_work_not_deviations(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "keep.py").write_text("k = 2\n", encoding="utf-8")

    decision = _settle(repo, context, snapshot, plan_files={"pyproject.toml", "keep.py"})

    assert decision.kept == {}
    assert not (context / "deviations.json").exists()


def test_working_tree_changes_are_recorded_and_settled_again_harmlessly(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    (repo / "helper.py").write_text("h = 1\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (repo / "ci.log").write_text("dev log\n", encoding="utf-8")
    settings = ScopeSettings()

    first = keep_working_tree_changes(
        repo_root=repo,
        plan_files={"pyproject.toml"},
        ignored={"ci.log"},
        context_dir=context,
        state_name="run-tests",
        settings=settings,
    )
    second = keep_working_tree_changes(
        repo_root=repo,
        plan_files={"pyproject.toml"},
        ignored={"ci.log"},
        context_dir=context,
        state_name="run-tests",
        settings=settings,
    )

    assert first.kept == {"helper.py": {"kind": "unplanned"}}
    assert first.rejected == {".env": "protected path"}
    assert second.kept == first.kept
    assert not (repo / ".env").exists()
    recorded = json.loads((context / "deviations.json").read_text())["files"]
    assert [entry["path"] for entry in recorded] == ["helper.py"]


def test_reverted_deviation_drops_out_of_the_commit(repo: Path, tmp_path: Path):
    context = tmp_path / "context"

    snapshot = capture_scope(repo)
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    _settle(repo, context, snapshot)

    # Once the coder removes a.py again, it no longer counts or gets committed.
    (repo / "a.py").unlink()

    files = authorized_files(plan_path=_plan(tmp_path), context_dir=context, repo_root=repo)
    assert sorted(path.name for path in files) == ["b.py", "pyproject.toml"]


def test_report_lists_unplanned_diffs_omits_lockfile_diffs_and_no_op_tasks(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "uv.lock").write_text("huge lock content\n", encoding="utf-8")
    (repo / "helper.py").write_text("h = 1\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/test_helper.py").write_text("def test_h():\n    assert True\n", encoding="utf-8")
    _settle(repo, context, snapshot)

    skipped = [
        {
            "id": "T12",
            "file_path": "scripts/publish.sh",
            "instructions": "Only adjust if it references the old repository path.",
        }
    ]
    report = write_unplanned_report(
        context_dir=context, repo_root=repo, skipped_tasks=skipped
    ).read_text()

    assert "### `helper.py` (unplanned)" in report
    assert "### `tests/test_helper.py` (test file: check no assertion was weakened)" in report
    assert "+h = 1" in report
    assert "- `uv.lock`: regenerated for `pyproject.toml` (diff omitted)" in report
    assert "huge lock content" not in report
    assert "### T12: `scripts/publish.sh`" in report
    assert "Only adjust if it references the old repository path." in report


@pytest.mark.parametrize(
    ("path", "protected"),
    [
        (".env", True),
        ("config/.env.local", True),
        (".env.example", False),
        ("certs/server.pem", True),
        (".jira2pr/artifacts/X-1/plan.yaml", True),
        ("src/environment.py", False),
    ],
)
def test_protected_paths(path: str, protected: bool):
    assert is_protected(path) is protected


def _plan(tmp_path: Path) -> Path:
    plan = tmp_path / "plan.yaml"
    plan.write_text(PLAN, encoding="utf-8")
    return plan

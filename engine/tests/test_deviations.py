"""Deviation policy for coder changes outside plan.yaml, against a real git tree."""

import json
import subprocess
from pathlib import Path

import pytest
from runtime.drivers.config import ScopeSettings
from runtime.workflow.deviations import (
    authorized_files,
    is_protected,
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


def _settle(repo: Path, context: Path, snapshot, settings: ScopeSettings | None = None):
    return settle_scope(
        snapshot,
        allowed={repo / "pyproject.toml"},
        plan_files={"pyproject.toml"},
        context_dir=context,
        state_name="implement",
        settings=settings or ScopeSettings(),
    )


def test_lockfile_and_small_extras_are_kept_and_recorded(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "pyproject.toml").write_text("[project]\nname = 'y'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("lock\n", encoding="utf-8")
    (repo / "helper.py").write_text("h = 1\n", encoding="utf-8")

    decision = _settle(repo, context, snapshot, ScopeSettings(max_unplanned_files=1))

    assert decision.rejected == {}
    assert decision.kept["uv.lock"] == {"kind": "lockfile", "manifest": "pyproject.toml"}
    assert decision.kept["helper.py"] == {"kind": "unplanned"}
    assert (repo / "uv.lock").is_file() and (repo / "helper.py").is_file()
    recorded = json.loads((context / "deviations.json").read_text())["files"]
    assert [entry["path"] for entry in recorded] == ["helper.py", "uv.lock"]


def test_deletions_protected_paths_and_over_budget_files_are_reverted(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "keep.py").unlink()
    (repo / ".github/workflows/ci.yml").write_text("on: pull_request\n", encoding="utf-8")
    (repo / ".env").write_text("TOKEN=x\n", encoding="utf-8")
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")

    decision = _settle(repo, context, snapshot, ScopeSettings(max_unplanned_files=1))

    assert decision.kept == {}
    assert decision.rejected == {
        ".env": "protected path",
        ".github/workflows/ci.yml": "protected path",
        "a.py": "over the limit of 1 unplanned file(s)",
        "b.py": "over the limit of 1 unplanned file(s)",
        "keep.py": "deletes a file",
    }
    assert (repo / "keep.py").read_text(encoding="utf-8") == "k = 1\n"
    assert (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8") == "on: push\n"
    assert not (repo / ".env").exists() and not (repo / "a.py").exists()
    assert not (context / "deviations.json").exists()


def test_budget_spans_attempts_and_frees_up_when_a_deviation_is_reverted(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    settings = ScopeSettings(max_unplanned_files=1)

    snapshot = capture_scope(repo)
    (repo / "a.py").write_text("a = 1\n", encoding="utf-8")
    assert _settle(repo, context, snapshot, settings).kept == {"a.py": {"kind": "unplanned"}}

    # A later attempt may keep editing a.py, but a second extra is over the limit.
    snapshot = capture_scope(repo)
    (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    decision = _settle(repo, context, snapshot, settings)
    assert list(decision.rejected) == ["b.py"]
    assert (repo / "a.py").read_text(encoding="utf-8") == "a = 2\n"

    # Once the coder removes a.py again, it no longer counts or gets committed.
    (repo / "a.py").unlink()
    snapshot = capture_scope(repo)
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    assert _settle(repo, context, snapshot, settings).kept == {"b.py": {"kind": "unplanned"}}

    files = authorized_files(plan_path=_plan(tmp_path), context_dir=context, repo_root=repo)
    assert [path.name for path in files] == ["pyproject.toml", "b.py"]


def test_report_shows_unplanned_diffs_and_omits_lockfile_diffs(repo: Path, tmp_path: Path):
    context = tmp_path / "context"
    snapshot = capture_scope(repo)
    (repo / "uv.lock").write_text("huge lock content\n", encoding="utf-8")
    (repo / "helper.py").write_text("h = 1\n", encoding="utf-8")
    _settle(repo, context, snapshot)

    report = write_unplanned_report(context_dir=context, repo_root=repo, settings=ScopeSettings()).read_text()

    assert "Unplanned files: 1 of 3 allowed" in report
    assert "- `uv.lock`: regenerated for `pyproject.toml` (diff omitted)" in report
    assert "+h = 1" in report
    assert "huge lock content" not in report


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

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from runtime.workflow.branch import BranchError, branch_name, ensure_ticket_branch


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a")
    _git(tmp_path, "add", "a.txt")
    _git(tmp_path, "commit", "-m", "init")
    return tmp_path


def test_branch_name_by_workflow():
    assert branch_name("feature", "SP-9629") == "feat/sp-9629"
    assert branch_name("bugfix", "SP-9629") == "fix/sp-9629"


def test_creates_branch_and_keeps_local_changes(repo: Path):
    (repo / "new.txt").write_text("wip")

    assert ensure_ticket_branch(repo, "feature", "SP-1") == "feat/sp-1"

    assert _git(repo, "branch", "--show-current") == "feat/sp-1"
    assert (repo / "new.txt").read_text() == "wip"


def test_is_idempotent_and_reuses_existing_branch(repo: Path):
    ensure_ticket_branch(repo, "feature", "SP-1")
    ensure_ticket_branch(repo, "feature", "SP-1")
    _git(repo, "checkout", "main")

    ensure_ticket_branch(repo, "feature", "SP-1")

    assert _git(repo, "branch", "--show-current") == "feat/sp-1"


def test_skips_outside_git_work_tree(tmp_path: Path):
    assert ensure_ticket_branch(tmp_path, "feature", "SP-1") is None


def test_raises_when_checkout_fails(repo: Path):
    _git(repo, "branch", "feat/sp-1")
    (repo / "a.txt").write_text("main change")
    _git(repo, "checkout", "-q", "feat/sp-1")
    (repo / "a.txt").write_text("branch change")
    _git(repo, "commit", "-am", "branch")
    _git(repo, "checkout", "-q", "main")
    (repo / "a.txt").write_text("dirty conflicting")

    with pytest.raises(BranchError):
        ensure_ticket_branch(repo, "feature", "SP-1")

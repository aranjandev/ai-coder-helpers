"""Tests for deterministic artifact normalization and validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from jira2pr.cli import main
from runtime.artifacts.normalizer import normalize_artifact
from runtime.artifacts.validator import (
    ArtifactValidationError,
    parse_pr_actions,
    validate_artifact,
)

PR_DESCRIPTION = """\
# PR

## Summary

Adds the thing.

```pr-actions
commit_message: "feat: add the thing"
pr_title: "Add the thing"
```
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def test_markdown_normalization_strips_fence_and_preamble(tmp_path):
    path = _write(
        tmp_path,
        "requirements.md",
        "Here is the document:\n```markdown\n# Req\n\n## Requirements\n\n- a\n```\n",
    )
    # The preamble sits before the fence, so the fence is not outermost; the
    # first heading is still found and everything before it is removed.
    assert normalize_artifact(path)
    text = path.read_text()
    assert text.startswith("# Req")
    validate_artifact(path, repo_root=tmp_path)


def test_outer_markdown_fence_is_removed(tmp_path):
    path = _write(tmp_path, "requirements.md", "```markdown\n# Req\n\n## Requirements\n\n- a\n```\n")
    assert normalize_artifact(path)
    assert path.read_text() == "# Req\n\n## Requirements\n\n- a\n"
    assert not normalize_artifact(path)


def test_requirements_without_requirements_section_is_rejected(tmp_path):
    path = _write(tmp_path, "requirements.md", "# Req\n\n## Description\n\ntext\n")
    with pytest.raises(ArtifactValidationError, match="'## Requirements'"):
        validate_artifact(path, repo_root=tmp_path)


def test_preamble_is_rejected_without_fix(tmp_path):
    path = _write(tmp_path, "requirements.md", "Sure!\n\n# Req\n\n## Requirements\n")
    with pytest.raises(ArtifactValidationError, match="preamble"):
        validate_artifact(path, repo_root=tmp_path)


def test_pr_description_requires_pr_actions(tmp_path):
    path = _write(tmp_path, "pr-description.md", "# PR\n\n## Summary\n\nx\n")
    with pytest.raises(ArtifactValidationError, match="pr-actions"):
        validate_artifact(path, repo_root=tmp_path)

    path.write_text(PR_DESCRIPTION, encoding="utf-8")
    validate_artifact(path, repo_root=tmp_path)
    assert parse_pr_actions(path) == {
        "commit_message": "feat: add the thing",
        "pr_title": "Add the thing",
    }


def test_review_checks_findings_against_sibling_plan(tmp_path):
    _write(
        tmp_path,
        "plan.yaml",
        "version: 1\ntasks:\n  - id: T1\n    file_path: a.py\n    edit_mode: create\n"
        "    instructions: x\n    dependencies: []\n",
    )
    review = _write(
        tmp_path,
        "review.md",
        "# Review\n\n```review-verdict\nverdict: changes_requested\nreason: r\n"
        "findings:\n  - file: b.py\n    instruction: fix\n```\n",
    )
    with pytest.raises(ArtifactValidationError, match="not a file_path"):
        validate_artifact(review, repo_root=tmp_path)


def test_plan_target_checks_can_be_skipped_after_implementation(tmp_path):
    (tmp_path / "a.py").write_text("x\n", encoding="utf-8")
    plan = _write(
        tmp_path,
        "plan.yaml",
        "version: 1\ntasks:\n  - id: T1\n    file_path: a.py\n    edit_mode: create\n"
        "    instructions: x\n    dependencies: []\ntests:\n  - id: TEST1\n    file_path: t.py\n"
        "    edit_mode: create\n    instructions: x\n    verifies: [a]\n    dependencies: [T1]\n",
    )
    with pytest.raises(ArtifactValidationError, match="already exists"):
        validate_artifact(plan, repo_root=tmp_path)
    validate_artifact(plan, repo_root=tmp_path, check_plan_targets=False)


def test_cli_validate_artifact_exit_codes(tmp_path, capsys):
    good = _write(tmp_path, "pr-description.md", f"```markdown\n{PR_DESCRIPTION}```\n")

    with pytest.raises(SystemExit) as exc_info:
        main(["validate-artifact", str(good), "--fix", "--repo-root", str(tmp_path)])
    assert exc_info.value.code == 0
    assert "OK: pr-description.md" in capsys.readouterr().out

    bad = _write(tmp_path, "requirements.md", "# Req\n")
    with pytest.raises(SystemExit) as exc_info:
        main(["validate-artifact", str(bad), "--repo-root", str(tmp_path)])
    assert exc_info.value.code == 1
    assert "ERROR: requirements.md" in capsys.readouterr().out

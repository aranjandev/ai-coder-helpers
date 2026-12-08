"""Tests for the repository file inventory (runtime.workflow.repository_context)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from runtime.workflow.repository_context import (
    _is_mapped_path,
    generate_repository_inventory,
)


def _git_repo(root: Path, files: dict[str, str]) -> Path:
    """Create a git repo at root tracking the given relative files."""

    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)

    for relative, content in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


def _generate(root: Path) -> str:
    return generate_repository_inventory(root)


@pytest.mark.parametrize(
    ("path", "mapped"),
    [
        ("src/app.py", True),
        (".env.example", True),
        (".github/agents/coder.agent.md", True),
        (".vscode/settings.json", False),
        ("src/.cache/data.json", False),
    ],
)
def test_is_mapped_path_hides_dot_folders_except_github(path, mapped):
    assert _is_mapped_path(Path(path)) is mapped


def test_hidden_folders_excluded_from_inventory_but_github_kept(tmp_path):
    root = _git_repo(
        tmp_path / "repo",
        {
            "README.md": "# hi\n",
            ".env.example": "KEY=value\n",
            ".vscode/settings.json": '{"editor.tabSize": 2}\n',
            ".github/model-tiers.json": '{"tier0": "fast"}\n',
        },
    )

    content = _generate(root)

    assert "README.md" in content
    assert ".env.example" in content
    assert ".github/model-tiers.json" in content
    assert ".vscode/settings.json" not in content
    assert "tracked_files: 3" in content
    # Files stay on disk and in git; only the map is affected.
    assert (root / ".vscode/settings.json").exists()

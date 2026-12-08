"""Ensure a workflow works on its own ticket branch.

Workers edit the working tree, and the submit state commits and pushes the
current branch. Without a dedicated branch those commits land on whatever
branch the user started from (often the default branch).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from runtime.logging_config import get_logger

logger = get_logger("workflow.branch")

BRANCH_TYPES = {"bugfix": "fix"}
DEFAULT_BRANCH_TYPE = "feat"


class BranchError(Exception):
    """Raised when the ticket branch cannot be created or checked out."""


def branch_name(workflow_name: str, ticket_key: str) -> str:
    """Return ``<type>/<ticket-key-lowercase>``, matching ``git.py create-branch``."""

    branch_type = BRANCH_TYPES.get(workflow_name, DEFAULT_BRANCH_TYPE)
    return f"{branch_type}/{ticket_key.lower()}"


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def ensure_ticket_branch(
    repo_root: Path,
    workflow_name: str,
    ticket_key: str,
) -> str | None:
    """Check out the ticket branch, creating it from HEAD if needed.

    Idempotent: does nothing when the branch is already checked out. Local
    changes carry over to the branch. Returns the branch name, or ``None``
    when ``repo_root`` is not inside a git work tree.
    """

    inside = _git(repo_root, "rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        logger.warning("%s is not a git work tree; skipping branch setup", repo_root)
        return None

    name = branch_name(workflow_name, ticket_key)

    current = _git(repo_root, "branch", "--show-current").stdout.strip()
    if current == name:
        return name

    exists = _git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}")
    if exists.returncode == 0:
        result = _git(repo_root, "checkout", name)
        action = "Checked out existing"
    else:
        result = _git(repo_root, "checkout", "-b", name)
        action = "Created"

    if result.returncode != 0:
        raise BranchError(
            f"Could not switch to branch '{name}': {result.stderr.strip()}"
        )

    logger.info("%s branch %s (was %s)", action, name, current or "detached HEAD")
    return name

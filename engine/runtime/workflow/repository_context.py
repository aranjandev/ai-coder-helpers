"""Repository file inventory for Jira2PR workers.

The planner receives ``repository-map.txt``: every non-hidden Git-tracked
path in the repository, taken from ``git ls-files``. Dot-prefixed folders are
omitted, except ``.github/``, which holds workflow configuration.

The inventory tells the planner which paths exist so it can choose correct
``modify`` and ``delete`` targets. Agents explore file contents themselves.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from runtime.logging_config import get_logger

logger = get_logger("workflow.repository_context")

DEFAULT_GIT_TIMEOUT_SECONDS = 30
DEFAULT_OUTPUT_FILENAME = "repository-map.txt"
ALLOWED_HIDDEN_DIRS = frozenset({".github"})


class RepositoryContextError(RuntimeError):
    """Raised when the repository inventory cannot be generated."""


def generate_repository_inventory(
    repo_root: Path,
    *,
    git_timeout: int = DEFAULT_GIT_TIMEOUT_SECONDS,
) -> str:
    """Return the repository-map text for a Git repository."""

    repo_root = repo_root.resolve()

    if not repo_root.is_dir():
        raise RepositoryContextError(
            f"Repository root does not exist: {repo_root}"
        )

    tracked_files = [
        path
        for path in _git_ls_files(repo_root, git_timeout)
        if _is_mapped_path(path)
    ]

    if not tracked_files:
        raise RepositoryContextError(
            f"No tracked files found in repository: {repo_root}"
        )

    logger.info(
        "Building repository inventory from %d tracked file(s)",
        len(tracked_files),
    )

    lines = [
        "# Repository Context",
        "",
        f"repository_root: {repo_root}",
        f"tracked_files: {len(tracked_files)}",
        "",
        "The Repository Files section below is the authoritative",
        "inventory of non-hidden Git-tracked paths for this repository",
        "snapshot. Dot-prefixed folders are omitted, except .github/.",
        "",
        "When selecting an existing file, use a path listed in that",
        "section. Do not infer that an unlisted path already exists.",
        "",
        "## Repository Files",
        "",
        *(path.as_posix() for path in tracked_files),
    ]

    return "\n".join(lines) + "\n"


def repository_context_path(
    *,
    context_dir: Path,
) -> Path:
    """Return the standard materialized repository-map path."""

    return context_dir / DEFAULT_OUTPUT_FILENAME


def materialize_repository_context(
    *,
    repo_root: Path,
    output_path: Path,
) -> Path:
    """Generate the repository inventory and write it atomically."""

    content = generate_repository_inventory(repo_root)

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f".{output_path.name}.tmp"
    )

    try:
        temporary_path.write_text(
            content,
            encoding="utf-8",
        )
        temporary_path.replace(output_path)
    finally:
        temporary_path.unlink(missing_ok=True)

    logger.info(
        "Repository context written to: %s",
        output_path,
    )

    return output_path


def _git_ls_files(
    repo_root: Path,
    git_timeout: int,
) -> list[Path]:
    """Return every Git-tracked file as a sorted repository-relative Path."""

    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=repo_root,
            capture_output=True,
            timeout=git_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RepositoryContextError(
            f"git ls-files timed out after {git_timeout} seconds"
        ) from exc
    except FileNotFoundError as exc:
        raise RepositoryContextError(
            "Unable to execute git. Ensure Git is installed "
            "and available on PATH."
        ) from exc
    except OSError as exc:
        raise RepositoryContextError(
            f"Unable to execute git ls-files: {exc}"
        ) from exc

    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", errors="replace").strip()
        raise RepositoryContextError(
            f"git ls-files exited with status {result.returncode}"
            + (f": {stderr}" if stderr else "")
        )

    files = [
        Path(entry.decode("utf-8", errors="surrogateescape"))
        for entry in result.stdout.split(b"\0")
        if entry
    ]

    return sorted(files, key=lambda path: path.as_posix())


def _is_mapped_path(path: Path) -> bool:
    """Return False when a path lives under a hidden (dot-prefixed) folder."""

    return not any(
        part.startswith(".") and part not in ALLOWED_HIDDEN_DIRS
        for part in path.parts[:-1]
    )

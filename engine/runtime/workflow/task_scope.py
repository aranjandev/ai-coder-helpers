"""Keep a coder attempt inside the files it is allowed to edit.

A coder invocation is given one editable file (or, for fix passes, the plan's
files). Backends can still edit other files. This module records the working
tree before the invocation and, afterwards, finds and reverts changes outside
the allowed set. ``deviations.py`` decides how each of those changes is recorded.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from runtime.logging_config import get_logger

logger = get_logger("workflow.task_scope")

# Written by jira2pr itself while an agent runs; never an agent's edit.
RUNTIME_DATA_PREFIXES = (".jira2pr/logs/", ".jira2pr/context/", ".jira2pr/state/")


@dataclass(frozen=True)
class ScopeSnapshot:
    """Working-tree state of every file that was changed when capture ran."""

    repo_root: Path
    contents: dict[str, bytes | None]


def capture_scope(repo_root: Path) -> ScopeSnapshot:
    root = repo_root.resolve()
    contents = {rel: _read(root / rel) for rel in changed_paths(root)}
    return ScopeSnapshot(repo_root=root, contents=contents)


def find_out_of_scope(snapshot: ScopeSnapshot, allowed: set[Path]) -> list[str]:
    """Return repo-relative paths outside ``allowed`` that changed since capture."""
    root = snapshot.repo_root
    allowed_rel = {_relative(root, path) for path in allowed}

    current = changed_paths(root)
    candidates = {
        rel
        for rel in (set(snapshot.contents) | current) - allowed_rel
        if not rel.startswith(RUNTIME_DATA_PREFIXES)
    }

    changed: list[str] = []
    for rel in sorted(candidates):
        if rel in snapshot.contents:
            if _read(root / rel) == snapshot.contents[rel]:
                continue
        elif rel not in current:
            continue
        changed.append(rel)
    return changed


def revert_paths(snapshot: ScopeSnapshot, paths: list[str]) -> None:
    """Restore each repo-relative path to its pre-invocation state.

    Files that were already dirty at capture time are restored to their
    captured bytes. Files that were clean are restored from git HEAD, or
    removed when git does not track them.
    """
    root = snapshot.repo_root
    for rel in paths:
        path = root / rel
        if rel in snapshot.contents:
            _restore_bytes(path, snapshot.contents[rel])
        else:
            _restore_from_head(root, rel, path)
        logger.warning("Reverted out-of-scope change: %s", rel)


def revert_out_of_scope(snapshot: ScopeSnapshot, allowed: set[Path]) -> list[str]:
    """Restore every file outside ``allowed`` to its pre-invocation state.

    Returns the repo-relative paths that were reverted.
    """
    reverted = find_out_of_scope(snapshot, allowed)
    revert_paths(snapshot, reverted)
    return reverted


def restore_from_head(root: Path, rel: str) -> None:
    """Restore one repo-relative path from git HEAD, or remove it when untracked."""
    _restore_from_head(root.resolve(), rel, root.resolve() / rel)


def tree_fingerprint(repo_root: Path, targets: Iterable[Path] = ()) -> dict[str, str | None]:
    """Digest the changed files of the working tree, for comparing two moments.

    ``targets`` (the plan's files) are always included, so the comparison also
    works where git cannot report changes. Files under ``.jira2pr/`` are
    skipped. A missing file has digest None.
    """
    root = repo_root.resolve()
    rels = {rel for rel in changed_paths(root) if not rel.startswith(".jira2pr/")}
    rels |= {_relative(root, path) for path in targets}
    return {rel: _digest(root / rel) for rel in sorted(rels)}


def tree_changed_since(
    before: dict[str, str | None],
    repo_root: Path,
    targets: Iterable[Path] = (),
) -> list[str]:
    """Return repo-relative paths whose digest differs from ``before``."""
    now = tree_fingerprint(repo_root, targets)
    return sorted(rel for rel in set(before) | set(now) if before.get(rel) != now.get(rel))


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def changed_paths(root: Path) -> set[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain", "-z", "--untracked-files=all"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        logger.warning(
            "git status failed in %s; out-of-scope edits cannot be checked: %s",
            root,
            result.stderr.strip() if result.stderr else "",
        )
        return set()

    entries = result.stdout.split("\0")
    paths: set[str] = set()
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        paths.add(path)
        # Renames and copies carry the original path as the next entry.
        if status[0] in ("R", "C") and index < len(entries):
            paths.add(entries[index])
            index += 1
    return paths


def _restore_from_head(root: Path, rel: str, path: Path) -> None:
    tracked = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"HEAD:{rel}"],
        capture_output=True,
        check=False,
    )
    if tracked.returncode == 0:
        subprocess.run(
            ["git", "-C", str(root), "checkout", "HEAD", "--", rel],
            capture_output=True,
            check=True,
        )
    elif path.is_file():
        path.unlink()


def _restore_bytes(path: Path, before: bytes | None) -> None:
    if before is None:
        if path.is_file():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(before)


def _read(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def _relative(root: Path, path: Path) -> str:
    return path.resolve().relative_to(root).as_posix()

"""Unplanned file changes: recorded for the reviewer, never a failure.

The coder is guided by the ``file_path`` targets in plan.yaml, but plan.yaml is
a guideline, not a boundary. A coder may change any file inside the repository,
may leave a planned file untouched, and may create or delete files the plan did
not list. None of that fails an attempt. Instead, every change outside the plan
is recorded in ``deviations.json``, shown to the reviewer in
``unplanned-changes.md`` (with diffs), and committed with the planned files.

Only two kinds of change are reverted, and both are silent:

1. Protected paths (``.jira2pr/``, CI config, secrets, ``scope.blocked_paths``).
2. Symlinks that point outside the repository.

The reviewer decides about everything recorded here, see the reviewer agent.
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from runtime.drivers.config import ScopeSettings
from runtime.logging_config import get_logger
from runtime.workflow.evidence import planned_changed_files
from runtime.workflow.task_scope import (
    ScopeSnapshot,
    changed_paths,
    find_out_of_scope,
    restore_from_head,
    revert_paths,
)

logger = get_logger("workflow.deviations")

DEVIATIONS_FILENAME = "deviations.json"
REPORT_FILENAME = "unplanned-changes.md"

KIND_LOCKFILE = "lockfile"
KIND_UNPLANNED = "unplanned"
KIND_DELETED = "deleted"

# Manifest file name -> lockfiles that package managers regenerate from it.
LOCKFILES: dict[str, tuple[str, ...]] = {
    "pyproject.toml": ("uv.lock", "poetry.lock", "pdm.lock"),
    "Pipfile": ("Pipfile.lock",),
    "package.json": (
        "package-lock.json",
        "npm-shrinkwrap.json",
        "yarn.lock",
        "pnpm-lock.yaml",
        "bun.lock",
        "bun.lockb",
    ),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
    "Gemfile": ("Gemfile.lock",),
    "composer.json": ("composer.lock",),
    "pubspec.yaml": ("pubspec.lock",),
    "mix.exs": ("mix.lock",),
}

# Always reverted, whatever the scope settings. Patterns without "/" also match the file name.
PROTECTED_PATHS: tuple[str, ...] = (
    ".jira2pr/*",
    ".github/workflows/*",
    ".github/actions/*",
    ".gitlab-ci.yml",
    ".circleci/*",
    "Jenkinsfile",
    "azure-pipelines.yml",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "id_ed25519*",
)
_ENV_FILES = (".env", ".env.*")
_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")

MAX_REPORT_DIFF_LINES = 200

# Written by jira2pr itself, never a coder edit.
IGNORED_PREFIXES = (".jira2pr/",)
TEST_PATH_HINTS = ("tests/", "test/", "__tests__/", "spec/")


@dataclass
class ScopeDecision:
    """Outcome of classifying the files a coder changed outside its scope."""

    # path -> {"kind": ..., and "manifest" for lockfiles}
    kept: dict[str, dict] = field(default_factory=dict)
    # path -> reason it is reverted (protected paths, symlinks out of the repository)
    rejected: dict[str, str] = field(default_factory=dict)


def is_protected(rel: str, extra: tuple[str, ...] = ()) -> bool:
    """Return whether a repo-relative path may never be kept as a deviation."""

    name = PurePosixPath(rel).name
    patterns = [*PROTECTED_PATHS, *extra]
    if not name.endswith(_ENV_TEMPLATE_SUFFIXES):
        patterns += _ENV_FILES

    for pattern in patterns:
        if fnmatch.fnmatchcase(rel, pattern):
            return True
        if "/" not in pattern and fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def lockfile_manifest(rel: str, manifests: set[str]) -> str | None:
    """Return the manifest ``rel`` is a lockfile for, or None.

    The lockfile must sit in the manifest's directory or above it (workspace
    lockfiles live at the workspace root).
    """

    path = PurePosixPath(rel)
    for manifest in sorted(manifests):
        candidate = PurePosixPath(manifest)
        if path.name not in LOCKFILES.get(candidate.name, ()):
            continue
        if candidate.parent == path.parent or path.parent in candidate.parent.parents:
            return manifest
    return None


def classify(
    paths: Iterable[str],
    *,
    repo_root: Path,
    manifests: set[str],
    settings: ScopeSettings,
) -> ScopeDecision:
    """Decide what happens to each changed file outside the plan.

    Nothing outside the plan fails an attempt. Protected paths and symlinks that
    point outside the repository are reverted. Everything else is kept and
    recorded; lockfiles and deleted files are labelled so the reviewer can see them.
    """

    root = repo_root.resolve()
    decision = ScopeDecision()

    for rel in sorted(paths):
        if is_protected(rel, settings.blocked_paths):
            decision.rejected[rel] = "protected path"
        elif escapes_repository(root, rel):
            decision.rejected[rel] = "symlink points outside the repository"
        elif manifest := lockfile_manifest(rel, manifests):
            decision.kept[rel] = {"kind": KIND_LOCKFILE, "manifest": manifest}
        elif not (root / rel).exists():
            decision.kept[rel] = {"kind": KIND_DELETED}
        else:
            decision.kept[rel] = {"kind": KIND_UNPLANNED}

    return decision


def escapes_repository(root: Path, rel: str) -> bool:
    """Return whether ``rel`` is a symlink whose target lies outside ``root``."""

    path = root / rel
    return path.is_symlink() and not path.resolve().is_relative_to(root)


def deviations_path(context_dir: Path) -> Path:
    return context_dir / DEVIATIONS_FILENAME


def read_deviations(context_dir: Path) -> dict[str, dict]:
    """Return every recorded deviation of the ticket, keyed by path."""

    path = deviations_path(context_dir)
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {entry["path"]: entry for entry in data.get("files", [])}


def record_deviations(*, context_dir: Path, kept: dict[str, dict], state_name: str) -> None:
    """Add newly kept files to ``deviations.json``. Existing entries stay."""

    if not kept:
        return

    entries = read_deviations(context_dir)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for rel, info in kept.items():
        entries.setdefault(rel, {"path": rel, **info, "state": state_name, "recorded_at": now})

    context_dir.mkdir(parents=True, exist_ok=True)
    deviations_path(context_dir).write_text(
        json.dumps({"files": [entries[rel] for rel in sorted(entries)]}, indent=2) + "\n",
        encoding="utf-8",
    )


def active_deviations(context_dir: Path, repo_root: Path) -> dict[str, dict]:
    """Return recorded deviations that are still changed in the working tree.

    A deviation the coder later reverted no longer counts and is not committed.
    """

    entries = read_deviations(context_dir)
    if not entries:
        return {}
    current = changed_paths(repo_root.resolve())
    return {rel: entry for rel, entry in entries.items() if rel in current}


def apply_decision(
    decision: ScopeDecision,
    *,
    revert: Callable[[list[str]], None],
    context_dir: Path,
    state_name: str,
) -> ScopeDecision:
    """Revert the rejected paths, then record the kept ones for the reviewer."""

    if decision.rejected:
        revert(sorted(decision.rejected))
        for rel, reason in sorted(decision.rejected.items()):
            logger.warning("Reverted %s: %s", rel, reason)

    record_deviations(context_dir=context_dir, kept=decision.kept, state_name=state_name)
    for rel, info in sorted(decision.kept.items()):
        logger.info("Recorded unplanned change for review: %s (%s)", rel, info["kind"])
    return decision


def settle_scope(
    snapshot: ScopeSnapshot,
    *,
    allowed: set[Path],
    plan_files: set[str],
    context_dir: Path,
    state_name: str,
    settings: ScopeSettings,
) -> ScopeDecision:
    """Settle the changes one coder invocation made outside its plan files.

    ``allowed`` are the files this invocation edits (plan targets). Deviations
    already recorded for the ticket are not changed again. ``plan_files`` are
    every plan target (repo-relative), used to recognise lockfiles.
    """

    root = snapshot.repo_root
    active = active_deviations(context_dir, root)
    candidates = [
        rel
        for rel in find_out_of_scope(snapshot, set(allowed) | {root / rel for rel in active})
        if rel not in plan_files or is_protected(rel, settings.blocked_paths)
    ]
    if not candidates:
        return ScopeDecision()

    decision = classify(
        candidates,
        repo_root=root,
        manifests=set(plan_files) | set(active),
        settings=settings,
    )
    return apply_decision(
        decision,
        revert=lambda paths: revert_paths(snapshot, paths),
        context_dir=context_dir,
        state_name=state_name,
    )


def keep_working_tree_changes(
    *,
    repo_root: Path,
    plan_files: set[str],
    ignored: set[str],
    context_dir: Path,
    state_name: str,
    settings: ScopeSettings,
) -> ScopeDecision:
    """Settle every change in the working tree that is outside the plan.

    Used after an agent run (run-tests, or an externally run coder) when no
    snapshot from before the run exists. ``ignored`` lists files that were
    already dirty when implementation started; they belong to the developer.
    Running it again is harmless: recorded deviations stay as they are.
    """

    root = repo_root.resolve()
    candidates = [
        rel
        for rel in changed_paths(root)
        if (rel not in plan_files or is_protected(rel, settings.blocked_paths))
        and rel not in ignored
        and not rel.startswith(IGNORED_PREFIXES)
    ]
    if not candidates:
        return ScopeDecision()

    decision = classify(
        candidates,
        repo_root=root,
        manifests=set(plan_files) | set(active_deviations(context_dir, root)),
        settings=settings,
    )
    return apply_decision(
        decision,
        revert=lambda paths: [restore_from_head(root, rel) for rel in paths],
        context_dir=context_dir,
        state_name=state_name,
    )


def authorized_files(
    *,
    plan_path: Path,
    context_dir: Path,
    repo_root: Path,
    include_lockfiles: bool = True,
) -> list[Path]:
    """Return plan targets followed by the ticket's active deviations."""

    root = repo_root.resolve()
    files = planned_changed_files(plan_path=plan_path, repo_root=root)
    seen = set(files)
    for rel, entry in sorted(active_deviations(context_dir, root).items()):
        if not include_lockfiles and entry.get("kind") == KIND_LOCKFILE:
            continue
        path = (root / rel).resolve()
        if path not in seen:
            seen.add(path)
            files.append(path)
    return files


def write_unplanned_report(
    *,
    context_dir: Path,
    repo_root: Path,
    skipped_tasks: list[dict[str, str]],
) -> Path:
    """Write ``unplanned-changes.md`` for the reviewer and the PR author.

    ``skipped_tasks`` are plan tasks whose file is unchanged (dicts with
    ``id``, ``file_path`` and ``instructions``). They are not failures, but the
    reviewer must confirm that the task's condition really does not apply.
    """

    root = repo_root.resolve()
    active = active_deviations(context_dir, root)
    lockfiles = {rel: e for rel, e in active.items() if e.get("kind") == KIND_LOCKFILE}
    others = sorted(rel for rel, e in active.items() if e.get("kind") != KIND_LOCKFILE)

    lines = ["# Unplanned changes", ""]
    lines.append(
        "These changes are not required by plan.yaml. They are recorded so the reviewer can "
        "check them. jira2pr commits them with the planned files unless the reviewer rejects them."
        if active
        else "No files outside plan.yaml were changed."
    )
    if active:
        lines += [
            "",
            (
                "Every file below needs an explicit accept or reject in review.md, with a reason. "
                "To reject one, add a `changes_requested` finding that names the file and tells the "
                "coder to revert or fix it."
            ),
        ]
        if others:
            lines += ["", "## Unplanned files", ""]
            for rel in others:
                lines += [f"### `{rel}` ({_describe(active[rel])})", "", "~~~diff", _file_diff(root, rel), "~~~", ""]
        if lockfiles:
            lines += ["## Lockfiles", ""]
            lines += [
                f"- `{rel}`: regenerated for `{entry.get('manifest', '?')}` (diff omitted)"
                for rel, entry in sorted(lockfiles.items())
            ]
            lines.append("")

    if skipped_tasks:
        lines += [
            "## Plan tasks with no change",
            "",
            (
                "These plan tasks left their file unchanged. The planner marked them as conditional, "
                "so no change is expected unless the condition holds. Check the condition yourself. "
                "If it holds, add a finding for the task's file_path."
            ),
            "",
        ]
        for task in skipped_tasks:
            lines += [
                f"### {task['id']}: `{task['file_path']}`",
                "",
                f"Instructions: {' '.join(task['instructions'].split())}",
                "",
            ]

    path = context_dir / REPORT_FILENAME
    context_dir.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    return path


def _describe(entry: dict) -> str:
    """Short label for the reviewer: what kind of change this is."""

    if entry.get("kind") == KIND_DELETED:
        return "deleted"
    rel = entry.get("path", "")
    if any(hint in f"{rel}/" for hint in TEST_PATH_HINTS) or PurePosixPath(rel).name.startswith("test_"):
        return "test file: check no assertion was weakened"
    return "unplanned"


def _file_diff(root: Path, rel: str) -> str:
    tracked = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"HEAD:{rel}"],
        capture_output=True,
        check=False,
    ).returncode == 0
    argv = (
        ["git", "-C", str(root), "diff", "--no-ext-diff", "HEAD", "--", rel]
        if tracked
        else ["git", "-C", str(root), "diff", "--no-ext-diff", "--no-index", "--", "/dev/null", rel]
    )
    result = subprocess.run(argv, capture_output=True, text=True, check=False)
    lines = (result.stdout or "").rstrip("\n").splitlines()
    if len(lines) > MAX_REPORT_DIFF_LINES:
        omitted = len(lines) - MAX_REPORT_DIFF_LINES
        lines = [*lines[:MAX_REPORT_DIFF_LINES], f"[... {omitted} more lines omitted by jira2pr ...]"]
    return "\n".join(lines)

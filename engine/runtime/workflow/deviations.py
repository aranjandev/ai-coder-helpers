"""Unplanned file changes a coder may keep.

The coder edits the ``file_path`` targets in plan.yaml. Some changes outside
them are harmless, such as a lockfile regenerated next to a planned manifest,
or a small helper the plan missed. These are kept rather than failing the
attempt. They are recorded in ``deviations.json``, shown to the reviewer in
``unplanned-changes.md``, and committed with the planned files.

Each changed file outside the allowed set is classified:

1. Deletions and protected paths (CI config, secrets, ``.jira2pr/``) are
   rejected.
2. A lockfile in the directory of an allowed manifest, or above it, is kept
   and not counted (``scope.allow_lockfiles``).
3. Other files are kept while the ticket's unplanned files stay within
   ``scope.max_unplanned_files``. Otherwise every new unplanned file of the
   attempt is rejected.

Rejected files are reverted and fail the attempt.
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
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
    revert_paths,
)

logger = get_logger("workflow.deviations")

DEVIATIONS_FILENAME = "deviations.json"
REPORT_FILENAME = "unplanned-changes.md"

KIND_LOCKFILE = "lockfile"
KIND_UNPLANNED = "unplanned"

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

# Never kept, whatever the budget. Patterns without "/" also match the file name.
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


@dataclass
class ScopeDecision:
    """Outcome of classifying the files a coder changed outside its scope."""

    # path -> {"kind": ..., and "manifest" for lockfiles}
    kept: dict[str, dict] = field(default_factory=dict)
    # path -> reason it cannot be kept
    rejected: dict[str, str] = field(default_factory=dict)

    def rejection_summary(self) -> str:
        return "; ".join(f"{path} ({reason})" for path, reason in sorted(self.rejected.items()))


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
    paths: list[str],
    *,
    repo_root: Path,
    manifests: set[str],
    settings: ScopeSettings,
    unplanned_in_use: int,
    protected: frozenset[str] = frozenset(),
) -> ScopeDecision:
    """Decide which out-of-scope changes may be kept.

    ``protected`` names files that are never kept here, such as another plan
    task's file during a single-task invocation.
    """

    root = repo_root.resolve()
    decision = ScopeDecision()
    unplanned: list[str] = []

    for rel in sorted(paths):
        if rel in protected:
            decision.rejected[rel] = "belongs to another plan task"
        elif not (root / rel).exists():
            decision.rejected[rel] = "deletes a file"
        elif is_protected(rel, settings.blocked_paths):
            decision.rejected[rel] = "protected path"
        elif settings.allow_lockfiles and (manifest := lockfile_manifest(rel, manifests)):
            decision.kept[rel] = {"kind": KIND_LOCKFILE, "manifest": manifest}
        else:
            unplanned.append(rel)

    limit = settings.max_unplanned_files
    if unplanned_in_use + len(unplanned) > limit:
        for rel in unplanned:
            decision.rejected[rel] = f"over the limit of {limit} unplanned file(s)"
    else:
        for rel in unplanned:
            decision.kept[rel] = {"kind": KIND_UNPLANNED}

    return decision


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


def unplanned_count(deviations: dict[str, dict]) -> int:
    return sum(1 for entry in deviations.values() if entry.get("kind") == KIND_UNPLANNED)


def settle_scope(
    snapshot: ScopeSnapshot,
    *,
    allowed: set[Path],
    plan_files: set[str],
    context_dir: Path,
    state_name: str,
    settings: ScopeSettings,
    protected: frozenset[str] = frozenset(),
) -> ScopeDecision:
    """Keep the out-of-scope changes the policy allows and revert the rest.

    ``allowed`` are the files this invocation may edit; deviations already
    recorded for the ticket are allowed too. ``plan_files`` are every plan
    target (repo-relative), used to recognise lockfiles.
    """

    root = snapshot.repo_root
    active = active_deviations(context_dir, root)
    candidates = find_out_of_scope(snapshot, set(allowed) | {root / rel for rel in active})
    if not candidates:
        return ScopeDecision()

    decision = classify(
        candidates,
        repo_root=root,
        manifests=set(plan_files) | set(active),
        settings=settings,
        unplanned_in_use=unplanned_count(active),
        protected=protected,
    )

    revert_paths(snapshot, sorted(decision.rejected))
    record_deviations(context_dir=context_dir, kept=decision.kept, state_name=state_name)
    for rel, info in sorted(decision.kept.items()):
        logger.warning("Kept unplanned change for review: %s (%s)", rel, info["kind"])

    return decision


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
    settings: ScopeSettings,
) -> Path:
    """Write ``unplanned-changes.md`` for the reviewer and the PR author."""

    root = repo_root.resolve()
    active = active_deviations(context_dir, root)
    lockfiles = {rel: e for rel, e in active.items() if e.get("kind") == KIND_LOCKFILE}
    unplanned = sorted(rel for rel, e in active.items() if e.get("kind") == KIND_UNPLANNED)

    lines = ["# Unplanned changes", ""]
    if not active:
        lines.append("No files outside plan.yaml were changed.")
    else:
        lines += [
            (
                "These files are not in plan.yaml. jira2pr kept them and will commit them "
                "with the planned files."
            ),
            "",
            (
                f"Unplanned files: {len(unplanned)} of {settings.max_unplanned_files} allowed "
                "(lockfiles do not count)."
            ),
            "",
            (
                "Accept or reject each file. To reject one, add a `changes_requested` finding "
                "that names the file and tells the coder to revert or fix it."
            ),
        ]
        if lockfiles:
            lines += ["", "## Lockfiles", ""]
            lines += [
                f"- `{rel}`: regenerated for `{entry.get('manifest', '?')}` (diff omitted)"
                for rel, entry in sorted(lockfiles.items())
            ]
        if unplanned:
            lines += ["", "## Unplanned files"]
            for rel in unplanned:
                lines += ["", f"### `{rel}`", "", "~~~diff", _file_diff(root, rel), "~~~"]

    path = context_dir / REPORT_FILENAME
    context_dir.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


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

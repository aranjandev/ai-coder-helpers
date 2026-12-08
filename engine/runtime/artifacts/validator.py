"""Deterministic validation for generated workflow artifacts.

Every execution mode runs these checks before any LLM judge sees an
artifact, and workers can run them on their own output through
``jira2pr validate-artifact``.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from runtime.workflow.approval import (
    APPROVAL_FIELD_VALUES,
    metadata_approval_value,
)
from runtime.workflow.review import (
    ReviewDecisionError,
    load_review_decision,
    planned_file_paths,
)

_PR_ACTIONS_BLOCK_RE = re.compile(
    r"```pr-actions\s*\n"
    r"(?P<content>.*?)"
    r"\n```\s*$",
    re.DOTALL,
)

_H2_HEADING_RE = re.compile(r"^##\s+(?P<title>.+?)\s*$", re.MULTILINE)

# Sections the runtime and downstream workers depend on. Other schema
# sections may be omitted, as the schemas allow.
REQUIRED_SECTIONS: dict[str, tuple[str, ...]] = {
    "requirements.md": ("Requirements",),
    "pr-description.md": ("Summary",),
}


class ArtifactValidationError(ValueError):
    """Raised when a generated artifact is invalid."""


def validate_plan(
    plan_path: Path,
    repo_root: Path,
    *,
    check_targets: bool = True,
) -> dict:
    """Parse and validate a generated plan.yaml.

    ``check_targets`` verifies that modify/delete targets exist and create
    targets do not. Disable it after implementation has started, when
    create targets legitimately exist.
    """

    try:
        data = yaml.safe_load(
            plan_path.read_text(encoding="utf-8")
        )
    except yaml.YAMLError as exc:
        raise ArtifactValidationError(
            f"Invalid YAML in {plan_path}: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise ArtifactValidationError(
            "plan.yaml must contain a YAML mapping"
        )

    if data.get("version") != 1:
        raise ArtifactValidationError(
            "plan.yaml must declare version: 1"
        )

    seen_ids: set[str] = set()

    _validate_plan_section(
        raw_entries=data.get("tasks"),
        section="tasks",
        kind="implementation",
        repo_root=repo_root,
        seen_ids=seen_ids,
        check_targets=check_targets,
    )

    _validate_plan_section(
        raw_entries=data.get("tests"),
        section="tests",
        kind="test",
        repo_root=repo_root,
        seen_ids=seen_ids,
        check_targets=check_targets,
    )

    return data


def _validate_plan_section(
    *,
    raw_entries: object,
    section: str,
    kind: str,
    repo_root: Path,
    seen_ids: set[str],
    check_targets: bool,
) -> None:
    """Validate one executable section of plan.yaml."""

    if not isinstance(raw_entries, list) or not raw_entries:
        raise ArtifactValidationError(
            f"plan.yaml must contain a non-empty {section} list"
        )

    allowed_edit_modes = (
        {"create", "modify", "delete"}
        if kind == "implementation"
        else {"create", "modify"}
    )

    repo_root = repo_root.resolve()

    for index, entry in enumerate(raw_entries):
        prefix = f"{section}[{index}]"

        if not isinstance(entry, dict):
            raise ArtifactValidationError(
                f"{prefix} must be a mapping"
            )

        task_id = entry.get("id")
        file_path = entry.get("file_path")
        edit_mode = entry.get("edit_mode")
        instructions = entry.get("instructions")
        dependencies = entry.get("dependencies")
        verifies = entry.get("verifies")

        # --------------------------------------------------------------
        # ID
        # --------------------------------------------------------------

        if not isinstance(task_id, str) or not task_id.strip():
            raise ArtifactValidationError(
                f"{prefix}.id must be a non-empty string"
            )

        task_id = task_id.strip()

        if task_id in seen_ids:
            raise ArtifactValidationError(
                f"Duplicate task id: {task_id}"
            )

        # --------------------------------------------------------------
        # File path
        # --------------------------------------------------------------

        if not isinstance(file_path, str) or not file_path.strip():
            raise ArtifactValidationError(
                f"{prefix}.file_path must be a non-empty string"
            )

        file_path = file_path.strip()

        # --------------------------------------------------------------
        # Edit mode
        # --------------------------------------------------------------

        if edit_mode not in allowed_edit_modes:
            raise ArtifactValidationError(
                f"{prefix}.edit_mode has unsupported value "
                f"{edit_mode!r}; expected one of "
                f"{sorted(allowed_edit_modes)}"
            )

        # --------------------------------------------------------------
        # Instructions
        # --------------------------------------------------------------

        if (
            not isinstance(instructions, str)
            or not instructions.strip()
        ):
            raise ArtifactValidationError(
                f"{prefix}.instructions must be non-empty"
            )

        # --------------------------------------------------------------
        # Dependencies
        # --------------------------------------------------------------

        if not isinstance(dependencies, list):
            raise ArtifactValidationError(
                f"{prefix}.dependencies must be a list"
            )

        if not all(
            isinstance(dependency, str) and dependency.strip()
            for dependency in dependencies
        ):
            raise ArtifactValidationError(
                f"{prefix}.dependencies must contain non-empty task IDs"
            )

        # Dependencies must refer to tasks already encountered.
        for dependency in dependencies:
            dependency = dependency.strip()

            if dependency not in seen_ids:
                raise ArtifactValidationError(
                    f"{prefix}.dependencies references unknown "
                    f"or later task '{dependency}'"
                )

        # --------------------------------------------------------------
        # Test-specific fields
        # --------------------------------------------------------------

        if kind == "test":
            if not isinstance(verifies, list) or not verifies:
                raise ArtifactValidationError(
                    f"{prefix}.verifies must be a non-empty list"
                )

            if not all(
                isinstance(item, str) and item.strip()
                for item in verifies
            ):
                raise ArtifactValidationError(
                    f"{prefix}.verifies must contain non-empty strings"
                )

        # --------------------------------------------------------------
        # Repository path validation
        # --------------------------------------------------------------

        target = (
            repo_root
            / file_path
        ).resolve()

        try:
            target.relative_to(repo_root)
        except ValueError as exc:
            raise ArtifactValidationError(
                f"{prefix}.file_path escapes repository root: "
                f"{file_path}"
            ) from exc

        if check_targets and edit_mode in {"modify", "delete"} and not target.is_file():
            raise ArtifactValidationError(
                f"{prefix}: {edit_mode} target does not exist: "
                f"{file_path}"
            )

        if check_targets and edit_mode == "create" and target.exists():
            raise ArtifactValidationError(
                f"{prefix}: create target already exists: "
                f"{file_path}"
            )

        # Only add this ID after validation so later entries may depend on it.
        seen_ids.add(task_id)


def parse_pr_actions(path: Path) -> dict[str, str]:
    """Return the action metadata from the trailing ``pr-actions`` block.

    ``commit_message`` is required. ``pr_title`` is optional because it is
    omitted when an existing pull request is updated.
    """

    match = _PR_ACTIONS_BLOCK_RE.search(path.read_text(encoding="utf-8"))

    if match is None:
        raise ArtifactValidationError(
            f"{path.name} must end with a ```pr-actions metadata block"
        )

    try:
        metadata = yaml.safe_load(match.group("content"))
    except yaml.YAMLError as exc:
        raise ArtifactValidationError(
            f"Unable to parse pr-actions metadata: {exc}"
        ) from exc

    if not isinstance(metadata, dict):
        raise ArtifactValidationError(
            "pr-actions metadata must contain a YAML mapping"
        )

    commit_message = metadata.get("commit_message")

    if not isinstance(commit_message, str) or not commit_message.strip():
        raise ArtifactValidationError(
            "pr-actions metadata must contain a non-empty commit_message"
        )

    result = {"commit_message": commit_message.strip()}

    pr_title = metadata.get("pr_title")

    if pr_title is not None:
        if not isinstance(pr_title, str) or not pr_title.strip():
            raise ArtifactValidationError(
                "pr_title must be a non-empty string when present"
            )
        result["pr_title"] = pr_title.strip()

    return result


def validate_markdown_sections(path: Path, required: tuple[str, ...]) -> None:
    """Require a leading heading and the given level-2 sections."""

    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()

    if not stripped:
        raise ArtifactValidationError(f"{path.name} is empty")

    if not stripped.startswith("#"):
        raise ArtifactValidationError(
            f"{path.name} must start with a Markdown heading; remove any "
            "preamble text before the first heading"
        )

    present = {
        match.group("title").strip().lower()
        for match in _H2_HEADING_RE.finditer(text)
    }

    missing = [title for title in required if title.lower() not in present]

    if missing:
        raise ArtifactValidationError(
            f"{path.name} is missing required section(s): "
            + ", ".join(f"'## {title}'" for title in missing)
        )


def validate_plan_approval_field(path: Path) -> None:
    """Reject an unrecognized ``Plan Approval Required`` value in Ticket Metadata.

    The field is optional. When absent, the executor requires plan approval.
    """

    value = metadata_approval_value(path.read_text(encoding="utf-8"))

    if value is not None and value.lower() not in APPROVAL_FIELD_VALUES:
        raise ArtifactValidationError(
            f"Ticket Metadata 'Plan Approval Required' must be Yes, No or "
            f"Unspecified (found: {value!r})"
        )


def validate_review(path: Path) -> None:
    """Validate review.md's trailing review-verdict block.

    Finding files are checked against a sibling plan.yaml when one exists.
    """

    plan_path = path.parent / "plan.yaml"
    allowed_files = planned_file_paths(plan_path) if plan_path.is_file() else None

    try:
        load_review_decision(path, allowed_files=allowed_files)
    except ReviewDecisionError as exc:
        raise ArtifactValidationError(str(exc)) from exc


def validate_artifact(
    path: Path,
    *,
    repo_root: Path,
    check_plan_targets: bool = True,
) -> None:
    """Validate an artifact by its file name.

    Raises ArtifactValidationError with an actionable message on failure.
    Artifacts without specific rules only need to be non-empty.
    """

    if not path.is_file():
        raise ArtifactValidationError(f"Artifact not found: {path}")

    if path.name == "plan.yaml":
        validate_plan(path, repo_root, check_targets=check_plan_targets)
        return

    if path.name == "review.md":
        validate_review(path)
        return

    if path.name in REQUIRED_SECTIONS:
        validate_markdown_sections(path, REQUIRED_SECTIONS[path.name])

    if path.name == "requirements.md":
        validate_plan_approval_field(path)

    if path.name == "pr-description.md":
        parse_pr_actions(path)
        return

    if not path.read_text(encoding="utf-8").strip():
        raise ArtifactValidationError(f"{path.name} is empty")

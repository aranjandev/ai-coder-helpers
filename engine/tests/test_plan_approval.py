"""Plan-approval flag parsing and artifact validation."""

from __future__ import annotations

import pytest

from runtime.artifacts.validator import (
    ArtifactValidationError,
    validate_plan_approval_field,
)
from runtime.workflow.approval import plan_approval_required


def _requirements(tmp_path, body: str):
    path = tmp_path / "requirements.md"
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("- **Plan Approval Required:** Yes", True),
        ("- Plan approval required: YES.", True),
        ("- plan_approval_required: true", True),
        ("- **Plan Approval Required:** No", False),
        ("- Plan approval required: no.", False),
        ("- **Plan Approval Required:** Unspecified", True),
        ("- Plan approval required: <Yes/No>", True),
        ("Nothing about approval here.", True),
        # A definite "Yes" anywhere wins over a "No" (fail safe).
        ("- **Plan Approval Required:** No\n\nNotes: Plan approval required: Yes", True),
        # An "Unspecified" field does not hide a definite answer in the ticket text.
        ("- **Plan Approval Required:** Unspecified\n\nPlan approval required: No", False),
    ],
)
def test_plan_approval_required_parsing(tmp_path, body, expected):
    assert plan_approval_required(_requirements(tmp_path, f"# R\n\n{body}\n")) is expected


def test_missing_requirements_file_requires_approval(tmp_path):
    assert plan_approval_required(tmp_path / "requirements.md") is True


def test_metadata_field_must_have_a_known_value(tmp_path):
    ok = _requirements(tmp_path, "# R\n\n## Ticket Metadata\n\n- **Plan Approval Required:** No\n")
    validate_plan_approval_field(ok)

    bad = _requirements(tmp_path, "# R\n\n## Ticket Metadata\n\n- **Plan Approval Required:** Maybe\n")
    with pytest.raises(ArtifactValidationError, match="Plan Approval Required"):
        validate_plan_approval_field(bad)


def test_placeholder_in_description_is_not_validated(tmp_path):
    path = _requirements(
        tmp_path,
        "# R\n\n## Ticket Metadata\n\n- Key: X-1\n\n## Description\n\nPlan approval required: <Yes/No>\n",
    )
    validate_plan_approval_field(path)

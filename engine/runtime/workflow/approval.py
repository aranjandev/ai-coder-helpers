"""Human plan-approval gate.

A state that declares ``approval: true`` in the workflow pauses the run once it
succeeds, until a human approves or rejects its artifact (``plan.yaml``). The
pause is persisted in the workflow state, so it survives across processes and
works the same for ``run``/``resume`` and the ``next``/``record`` step protocol.

Whether the gate applies is decided by ``requirements.md`` through the
``Plan Approval Required`` field, parsed here deterministically.
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path

AWAITING_APPROVAL = "awaiting_approval"
APPROVAL_KEY = "approval"

APPROVAL_PENDING = "pending"
APPROVAL_APPROVED = "approved"

# How an approval was granted. Only a human approval is re-verified against the
# artifact hash; automatic and not-required approvals do not block on edits.
MODE_HUMAN = "human"
MODE_AUTO = "auto"
MODE_NOT_REQUIRED = "not_required"

# Accepted values of the Ticket Metadata field. Anything else is invalid there.
APPROVAL_FIELD_VALUES = frozenset({"yes", "no", "true", "false", "unspecified"})

# "Plan approval required: Yes", "**Plan Approval Required:** No",
# "- plan_approval_required: true"
_FIELD_RE = re.compile(
    r"plan[ _-]*approval[ _-]*required[\s*_`]*:[\s*_`]*(?P<value>[^\s*_`.,;)]+)",
    re.IGNORECASE,
)

_METADATA_HEADING_RE = re.compile(r"^##\s+Ticket Metadata\s*$", re.MULTILINE)
_H2_RE = re.compile(r"^##\s+", re.MULTILINE)

_TRUE = frozenset({"yes", "true", "y"})
_FALSE = frozenset({"no", "false", "n"})


class ApprovalError(RuntimeError):
    """Raised when an approval action is not valid for the workflow state."""


def _definite(value: str) -> bool | None:
    value = value.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return None


def plan_approval_required(requirements_path: Path) -> bool:
    """Return whether a human must approve the plan.

    Fails safe: approval is required unless the document states a definite
    "No" and no definite "Yes". A missing file, a missing field, a placeholder
    such as ``<Yes/No>`` or ``Unspecified`` all require approval.
    """

    if not requirements_path.is_file():
        return True

    text = requirements_path.read_text(encoding="utf-8")
    answers = [
        answer
        for match in _FIELD_RE.finditer(text)
        if (answer := _definite(match.group("value"))) is not None
    ]

    return not answers or any(answers)


def metadata_approval_value(text: str) -> str | None:
    """Return the raw ``Plan Approval Required`` value in Ticket Metadata, if any."""

    heading = _METADATA_HEADING_RE.search(text)
    if heading is None:
        return None

    start = heading.end()
    following = _H2_RE.search(text, start)
    section = text[start : following.start() if following else len(text)]

    match = _FIELD_RE.search(section)
    return match.group("value") if match else None


def file_sha256(path: Path) -> str | None:
    """Return the SHA-256 of a file, or None when it does not exist."""

    if not path.is_file():
        return None

    return hashlib.sha256(path.read_bytes()).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

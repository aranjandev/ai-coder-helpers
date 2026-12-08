"""Safe normalization of generated workflow artifacts.

Normalization only removes wrapping that models commonly add around an
artifact. It never changes the artifact's content:

- YAML artifacts: an outer Markdown code fence.
- Markdown artifacts: an outer ``markdown``/``md`` code fence and any
  preamble text before the first heading.
"""

from __future__ import annotations

import re
from pathlib import Path

_FENCED_YAML = re.compile(
    r"^\s*```(?:yaml|yml)?\s*\n"
    r"(.*?)"
    r"\n```\s*$",
    re.DOTALL | re.IGNORECASE,
)

_FENCED_MARKDOWN = re.compile(
    r"^\s*```(?:markdown|md)\s*\n"
    r"(.*)"
    r"\n```\s*$",
    re.DOTALL | re.IGNORECASE,
)

_HEADING = re.compile(r"^#{1,6}\s", re.MULTILINE)


def normalize_yaml_text(text: str) -> str:
    """Remove an outer Markdown fence from YAML text."""

    match = _FENCED_YAML.match(text)
    body = text if match is None else match.group(1)
    return body.rstrip() + "\n"


def normalize_markdown_text(text: str) -> str:
    """Remove an outer fence and any preamble before the first heading."""

    match = _FENCED_MARKDOWN.match(text)
    if match is not None:
        text = match.group(1)

    heading = _HEADING.search(text)
    if heading is not None:
        text = text[heading.start():]

    return text.rstrip() + "\n"


def normalize_artifact(path: Path) -> bool:
    """Normalize an artifact in place. Return True when the file changed."""

    if path.suffix in {".yaml", ".yml"}:
        normalize = normalize_yaml_text
    elif path.suffix == ".md":
        normalize = normalize_markdown_text
    else:
        return False

    text = path.read_text(encoding="utf-8")
    normalized = normalize(text)

    if normalized == text:
        return False

    path.write_text(normalized, encoding="utf-8")
    return True

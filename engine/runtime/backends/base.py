"""Executor-facing interface for running workflow roles.

The executor and invokers describe *what* a role must do; an
``AgentBackend`` decides *how* it runs. ``DriverBackend`` runs roles through
agent CLIs (Copilot CLI, Claude Code); ``MockBackend`` is the offline test
double.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class AgentBackend(ABC):
    """Run workflow roles."""

    @abstractmethod
    def produce_artifact(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        output_file: Path,
        repo_root: Path,
        extra_tools: frozenset[str] = frozenset(),
    ) -> None:
        """Write one workflow artifact to ``output_file``."""

    @abstractmethod
    def produce_structured(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        output_file: Path,
        repo_root: Path,
        json_schema: dict,
    ) -> None:
        """Write a JSON object matching ``json_schema`` to ``output_file``."""

    @abstractmethod
    def edit_repository(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        edit_files: list[Path],
        repo_root: Path,
        brief: str = "",
    ) -> None:
        """Edit the given repository files. ``brief`` describes the work."""

    def fix_repository(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        edit_files: list[Path],
        repo_root: Path,
        test_command: str,
        lint_command: str,
        brief: str = "",
    ) -> None:
        """Fix failing tests or lint, guided by feedback in ``read_files``.

        The executor re-verifies afterwards and owns the attempt budget, so a
        backend performs one attempt per call.
        """

        self.edit_repository(
            role=role,
            instructions=instructions,
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=brief,
        )

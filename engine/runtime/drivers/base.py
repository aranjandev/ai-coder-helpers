"""Driver contract: run one agent invocation through an agent CLI.

A driver turns a platform-neutral :class:`AgentInvocation` into a
non-interactive CLI call (``copilot -p``, ``claude -p``) and returns the
agent's final response. Drivers never decide workflow outcomes; the executor
validates everything an agent produces.

Canonical tool vocabulary (mapped to CLI permissions by each driver):

=================  ====================================================
``fs.read``        read files in the workspace
``fs.write``       create and edit files (scope enforced by the executor)
``shell.run``      run the commands in ``AgentInvocation.shell_commands`` (by command prefix)
``shell.git-read`` read-only git commands (``git diff``, ``git status``, ...)
``web.fetch``      fetch web pages
=================  ====================================================

``git push``, ``git commit`` and ``gh`` are always denied: commits and pull
requests are executor-owned actions.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from runtime.logging_config import get_logger

logger = get_logger("drivers")

FS_READ = "fs.read"
FS_WRITE = "fs.write"
SHELL_RUN = "shell.run"
SHELL_GIT_READ = "shell.git-read"
WEB_FETCH = "web.fetch"

TOOLS = frozenset({FS_READ, FS_WRITE, SHELL_RUN, SHELL_GIT_READ, WEB_FETCH})

ALWAYS_DENIED_GIT = ("git push", "git commit", "git reset", "git checkout", "git rebase")
GIT_READ_COMMANDS = ("git diff", "git status", "git log", "git show")

DEFAULT_TIMEOUT_SECONDS = 1800

_SUBCOMMAND = re.compile(r"^[A-Za-z][\w.-]*$")


def command_prefix(command: str) -> str:
    """Return the ``command [subcommand]`` prefix used in CLI permission rules.

    Agent-CLI permission rules match a command and its subcommand, not a full
    command line: ``jira2pr validate-artifact <path> --fix`` is allowed by a
    rule for ``jira2pr validate-artifact``.
    """

    tokens = shlex.split(command)
    if not tokens:
        return command
    if len(tokens) > 1 and _SUBCOMMAND.match(tokens[1]):
        return f"{tokens[0]} {tokens[1]}"
    return tokens[0]


class AgentInvocationError(RuntimeError):
    """An agent run failed at run time (timeout, non-zero exit, bad output).

    The workflow counts this as a failed attempt of the current state.
    """


class DriverUnavailableError(RuntimeError):
    """A driver cannot run (CLI missing, bad configuration). Stops the run."""


@dataclass(frozen=True)
class Endpoint:
    """Where a role's model is served.

    ``kind`` selects a driver-specific mapping:

    - ``ollama``: a local or remote Ollama server at ``base_url``.
    - ``anthropic``: an Anthropic-compatible API at ``base_url`` (Claude Code).
    - ``copilot-providers``: a Copilot CLI ``providers.json`` at ``providers_config``.

    ``env`` is passed through verbatim for anything else.
    """

    kind: str | None = None
    base_url: str | None = None
    auth_token: str | None = None
    providers_config: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentInvocation:
    role: str
    model: str
    message: str
    repo_root: Path
    tools: frozenset[str]
    instructions: Path | None = None
    shell_commands: tuple[str, ...] = ()
    json_schema: dict | None = None
    endpoint: Endpoint | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_turns: int | None = None
    extra_args: tuple[str, ...] = ()
    # Metadata for logging and the step protocol; drivers do not enforce it.
    output_file: Path | None = None
    # Paths the role may write. A directory grants everything beneath it.
    write_scope: tuple[Path, ...] = ()
    # Plan targets the role is asked to edit first (repository-editing roles).
    edit_files: tuple[Path, ...] = ()

    def __post_init__(self) -> None:
        unknown = set(self.tools) - TOOLS
        if unknown:
            raise ValueError(f"Unknown tool(s): {sorted(unknown)}")


@dataclass(frozen=True)
class InvocationResult:
    text: str
    argv: tuple[str, ...]
    duration_seconds: float


class Driver(ABC):
    """Base class for agent-CLI drivers."""

    name: ClassVar[str]
    executable: ClassVar[str]
    # Failure text meaning the CLI cannot run at all (for example, not logged
    # in). Such failures stop the run instead of consuming worker retries.
    unavailable_markers: ClassVar[tuple[str, ...]] = (
        "not logged in",
        "please run /login",
        "not authenticated",
        "authentication required",
    )

    def __init__(self, *, executable: str | None = None, log_dir: Path | None = None) -> None:
        self._executable = executable or self.executable
        self._log_dir = log_dir

    @abstractmethod
    def build_command(self, invocation: AgentInvocation) -> tuple[list[str], dict[str, str], str | None]:
        """Return ``(argv, env overrides, stdin)`` for an invocation."""

    @abstractmethod
    def parse_output(self, stdout: str) -> str:
        """Return the agent's final response from the CLI's stdout."""

    def failure_detail(self, stdout: str, stderr: str) -> str:
        """Return a short explanation of a failed run."""
        return (stderr or stdout or "").strip()[-2000:]

    def run(self, invocation: AgentInvocation) -> InvocationResult:
        argv, env, stdin = self.build_command(invocation)

        if shutil.which(argv[0]) is None:
            raise DriverUnavailableError(
                f"Driver '{self.name}' requires '{argv[0]}' on PATH"
            )

        logger.info(
            "Running %s for role '%s' (model=%s, tools=%s)",
            self.name,
            invocation.role,
            invocation.model,
            ",".join(sorted(invocation.tools)),
        )
        logger.debug("Driver argv: %s", _redact(argv))

        started = time.monotonic()
        try:
            completed = subprocess.run(
                argv,
                cwd=invocation.repo_root,
                env={**os.environ, **env},
                input=stdin,
                capture_output=True,
                text=True,
                timeout=invocation.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AgentInvocationError(
                f"{self.name} timed out after {invocation.timeout_seconds}s "
                f"(role '{invocation.role}')"
            ) from exc
        except OSError as exc:
            raise DriverUnavailableError(f"Unable to run {argv[0]}: {exc}") from exc

        duration = time.monotonic() - started
        self._write_transcript(invocation, argv, completed, duration)

        if completed.returncode != 0:
            detail = self.failure_detail(completed.stdout, completed.stderr)
            message = f"{self.name} exited {completed.returncode} (role '{invocation.role}'): {detail}"
            if any(marker in detail.lower() for marker in self.unavailable_markers):
                raise DriverUnavailableError(message)
            raise AgentInvocationError(message)

        return InvocationResult(
            text=self.parse_output(completed.stdout),
            argv=tuple(argv),
            duration_seconds=duration,
        )

    def _write_transcript(
        self,
        invocation: AgentInvocation,
        argv: list[str],
        completed: subprocess.CompletedProcess,
        duration: float,
    ) -> None:
        if self._log_dir is None:
            return
        self._log_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%dT%H%M%S")
        path = self._log_dir / f"{stamp}-{invocation.role}-{self.name}.log"
        path.write_text(
            f"argv: {_redact(argv)}\nexit: {completed.returncode}\nduration: {duration:.1f}s\n"
            f"--- message ---\n{invocation.message}\n"
            f"--- stdout ---\n{completed.stdout}\n--- stderr ---\n{completed.stderr}\n",
            encoding="utf-8",
        )
        logger.debug("Driver transcript: %s", path)


def _redact(argv: list[str]) -> str:
    """Shorten long prompt arguments in logs."""
    return " ".join(arg if len(arg) <= 200 else f"<{len(arg)} chars>" for arg in argv)

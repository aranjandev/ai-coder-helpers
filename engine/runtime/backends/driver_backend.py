"""Run workflow roles through agent-CLI drivers.

``DriverBackend`` turns each role request into an :class:`AgentInvocation`:
the prompt, the read and write scope, the tools the role may use, and the
model and endpoint configured for the role in ``execution.yaml``. The same
prompts are returned by ``jira2pr next`` for IDE orchestrators, so every
execution mode gives a role identical instructions.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

from runtime.backends.base import AgentBackend
from runtime.drivers import create_driver
from runtime.drivers.base import (
    FS_READ,
    FS_WRITE,
    SHELL_RUN,
    AgentInvocation,
    AgentInvocationError,
    Driver,
)
from runtime.drivers.config import ExecutionConfig, ScopeSettings
from runtime.logging_config import get_logger

logger = get_logger("backends.driver")

_JSON_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL)


def jira2pr_command() -> str:
    """Return the shell command that runs this jira2pr installation."""

    if shutil.which("jira2pr"):
        return "jira2pr"
    return f"{sys.executable} -m jira2pr.cli"


def extract_json_object(text: str) -> dict:
    """Parse the first JSON object in an agent reply.

    Accepts a bare object, an object inside a code fence, or an object
    surrounded by prose. Raises ValueError when no object parses.
    """

    candidates = [text.strip()]
    candidates += [match.group(1).strip() for match in _JSON_FENCE.finditer(text)]

    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        candidates.append(text[start : end + 1])

    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value

    raise ValueError("reply does not contain a JSON object")


class DriverBackend(AgentBackend):
    """Route each role to its configured driver."""

    def __init__(
        self,
        execution: ExecutionConfig,
        *,
        log_dir: Path | None = None,
        drivers: dict[str, Driver] | None = None,
    ) -> None:
        self._execution = execution
        self._log_dir = log_dir
        self._drivers: dict[str, Driver] = dict(drivers or {})

    # ------------------------------------------------------------------
    # AgentBackend
    # ------------------------------------------------------------------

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
        validate = f"{jira2pr_command()} validate-artifact {output_file} --fix"
        output_file.parent.mkdir(parents=True, exist_ok=True)
        message = "\n\n".join(
            part
            for part in (
                _header(role, repo_root),
                _read_section(read_files, instructions),
                _feedback_section(read_files, output_file=output_file),
                (
                    f"Task: write the `{output_file.name}` artifact to exactly this path:\n"
                    f"{output_file}\n\n"
                    "- Its folder already exists. Create or overwrite the file with your "
                    "file-editing tool; do not use shell commands to write it.\n"
                    "- The file must contain only the artifact, following its schema exactly: "
                    "no preamble, no commentary, and no code fence around the whole document.\n"
                    "- Do not create or modify any other file."
                ),
                (
                    f"After writing the file, run `{validate}` and fix every reported error "
                    "until it prints OK. That is the only shell command you may run."
                ),
                "Reply with one line summarizing what you wrote.",
            )
            if part
        )

        self._invoke(
            role=role,
            instructions=instructions,
            message=message,
            repo_root=repo_root,
            tools=frozenset({FS_READ, FS_WRITE, SHELL_RUN}) | extra_tools,
            shell_commands=(validate,),
            output_file=output_file,
            write_scope=(output_file,),
        )

        if not output_file.is_file():
            raise AgentInvocationError(
                f"Role '{role}' finished without writing {output_file}"
            )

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
        schema_text = json.dumps(json_schema, indent=2)
        message = "\n\n".join(
            part
            for part in (
                _header(role, repo_root),
                _read_section(read_files, instructions),
                (
                    "Reply with ONLY one JSON object that matches this JSON Schema. "
                    "No prose, no code fence, and do not write any files.\n\n"
                    f"{schema_text}"
                ),
            )
            if part
        )

        reply = self._invoke(
            role=role,
            instructions=instructions,
            message=message,
            repo_root=repo_root,
            tools=frozenset({FS_READ}),
            json_schema=json_schema,
            output_file=output_file,
        )

        try:
            data = _check_required(extract_json_object(reply), json_schema)
        except ValueError as exc:
            logger.warning("Role '%s' returned invalid JSON (%s); asking once more", role, exc)
            retry = (
                f"{message}\n\nYour previous reply was rejected: {exc}. "
                "Reply with only the JSON object."
            )
            reply = self._invoke(
                role=role,
                instructions=instructions,
                message=retry,
                repo_root=repo_root,
                tools=frozenset({FS_READ}),
                json_schema=json_schema,
                output_file=output_file,
            )
            try:
                data = _check_required(extract_json_object(reply), json_schema)
            except ValueError:
                # Keep the raw reply; the caller reports it as invalid output.
                output_file.parent.mkdir(parents=True, exist_ok=True)
                output_file.write_text(reply, encoding="utf-8")
                return

        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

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
        self._edit(
            role=role,
            instructions=instructions,
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=brief,
            verification_note=False,
        )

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
        fix_brief = (
            "Tests or lint failed after the last implementation attempt. The test and lint "
            "results are among the files to read. Fix the failures in the files you may edit."
        )
        self._edit(
            role=role,
            instructions=instructions,
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=f"{fix_brief}\n\n{brief}".strip(),
            verification_note=True,
        )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def build_edit_message(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        edit_files: list[Path],
        repo_root: Path,
        brief: str,
    ) -> tuple[str, tuple[str, ...]]:
        """Return the edit prompt and the shell commands it may run."""

        commands = self._verification_commands()
        verify = f"{jira2pr_command()} verify-implementation"

        edit_list = "\n".join(
            f"- {_relative(path, repo_root)}" for path in edit_files
        )

        run_section = (
            "Before finishing, run these commands and fix failures in your files:\n"
            + "\n".join(f"- `{command}`" for command in (*commands, verify))
            + f"\n\n`{verify}` also confirms that every plan task changed its file and "
            "reports changes outside the plan."
        )

        message = "\n\n".join(
            part
            for part in (
                _header(role, repo_root),
                _read_section(read_files, instructions),
                _feedback_section(read_files),
                brief,
                (
                    "You may create, edit or delete ONLY these repository files:\n"
                    f"{edit_list}\n\n"
                    f"{_scope_rules(self._execution.scope)} "
                    "If the work truly needs another file, name it and the reason in your reply."
                ),
                run_section,
                "Do not run git commit, git push, or create pull requests.",
                "Reply with a short summary listing the task IDs you completed.",
            )
            if part
        )

        return message, (*commands, verify)

    def _edit(
        self,
        *,
        role: str,
        instructions: Path,
        read_files: list[Path],
        edit_files: list[Path],
        repo_root: Path,
        brief: str,
        verification_note: bool,
    ) -> None:
        message, commands = self.build_edit_message(
            role=role,
            instructions=instructions,
            read_files=read_files,
            edit_files=edit_files,
            repo_root=repo_root,
            brief=brief,
        )

        self._invoke(
            role=role,
            instructions=instructions,
            message=message,
            repo_root=repo_root,
            tools=frozenset({FS_READ, FS_WRITE, SHELL_RUN}),
            shell_commands=commands,
            write_scope=tuple(edit_files),
        )

    def _verification_commands(self) -> tuple[str, ...]:
        verification = self._execution.verification
        return tuple(
            command
            for command in (
                verification.get("test_command", ""),
                verification.get("lint_command", ""),
            )
            if command.strip()
        )

    def build_invocation(
        self,
        *,
        role: str,
        instructions: Path | None,
        message: str,
        repo_root: Path,
        tools: frozenset[str],
        shell_commands: tuple[str, ...] = (),
        json_schema: dict | None = None,
        output_file: Path | None = None,
        write_scope: tuple[Path, ...] = (),
    ) -> AgentInvocation:
        settings = self._execution.role(role)
        return AgentInvocation(
            role=role,
            model=settings.model,
            message=message,
            repo_root=repo_root.resolve(),
            tools=tools,
            instructions=instructions,
            shell_commands=shell_commands,
            json_schema=json_schema,
            endpoint=settings.endpoint,
            timeout_seconds=settings.timeout_seconds,
            max_turns=settings.max_turns,
            extra_args=settings.extra_args,
            output_file=output_file,
            write_scope=write_scope,
        )

    def _invoke(self, **kwargs) -> str:
        invocation = self.build_invocation(**kwargs)
        return self.execute(invocation)

    def execute(self, invocation: AgentInvocation) -> str:
        """Run an invocation on its role's driver and return the reply."""

        driver_name = self._execution.role(invocation.role).driver
        driver = self._drivers.get(driver_name)
        if driver is None:
            driver = create_driver(driver_name, log_dir=self._log_dir)
            self._drivers[driver_name] = driver
        return driver.run(invocation).text


def _header(role: str, repo_root: Path) -> str:
    return (
        f"You are the jira2pr `{role}` agent, working in the repository at {repo_root}. "
        "Work non-interactively: nobody will answer questions."
    )


def _read_section(read_files: list[Path], instructions: Path | None) -> str:
    paths = [
        path
        for path in read_files
        if instructions is None or path.resolve() != instructions.resolve()
    ]
    if not paths:
        return ""
    return "Read these files before starting:\n" + "\n".join(f"- {path}" for path in paths)


def _feedback_section(read_files: list[Path], *, output_file: Path | None = None) -> str:
    feedback = [path for path in read_files if path.name.endswith("-feedback.json")]
    if not feedback:
        return ""
    text = (
        "A previous attempt was rejected. Fix the problems described in "
        + ", ".join(str(path) for path in feedback)
        + " first."
    )
    if output_file is not None and output_file.is_file():
        text += f" {output_file} already exists: correct it rather than starting over."
    return text


def _relative(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _scope_rules(scope: ScopeSettings) -> str:
    """Describe what happens to changes outside the editable files."""

    kept = []
    if scope.allow_lockfiles:
        kept.append("a lockfile regenerated for a manifest you edit (e.g. uv.lock for pyproject.toml)")
    if scope.max_unplanned_files:
        kept.append(f"up to {scope.max_unplanned_files} other file(s) in total, which the reviewer checks")
    if not kept:
        return "Changes to any other file are reverted automatically and fail the attempt."
    return (
        "Avoid changing other files. jira2pr keeps "
        + " and ".join(kept)
        + ". Deleting files, editing protected paths (CI config, secrets, .jira2pr/), "
        "or going over that limit is reverted automatically and fails the attempt."
    )


def _check_required(data: dict, schema: dict) -> dict:
    missing = [key for key in schema.get("required", []) if key not in data]
    if missing:
        raise ValueError(f"JSON object is missing required key(s): {', '.join(missing)}")
    return data

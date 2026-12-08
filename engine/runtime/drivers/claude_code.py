"""Claude Code driver (``claude -p``)."""

from __future__ import annotations

import json

from runtime.drivers.base import (
    ALWAYS_DENIED_GIT,
    FS_WRITE,
    GIT_READ_COMMANDS,
    SHELL_GIT_READ,
    SHELL_RUN,
    WEB_FETCH,
    AgentInvocation,
    AgentInvocationError,
    Driver,
    command_prefix,
)


class ClaudeCodeDriver(Driver):
    """Run a role with ``claude -p`` and JSON output.

    The prompt is sent on stdin, the role instructions are appended to the
    system prompt, and ``--permission-mode dontAsk`` denies any tool that is
    not explicitly allowed. Structured output uses ``--json-schema``. Local
    or alternative models are selected with an Anthropic-compatible endpoint
    (for example Ollama), passed through ``ANTHROPIC_BASE_URL``.
    """

    name = "claude-code"
    executable = "claude"

    def build_command(self, invocation: AgentInvocation) -> tuple[list[str], dict[str, str], str | None]:
        tools = invocation.tools
        available = ["Read", "Glob", "Grep"]
        allowed = ["Read", "Glob", "Grep"]

        if FS_WRITE in tools:
            available += ["Edit", "Write"]
            allowed += ["Edit", "Write"]

        bash_rules: list[str] = []
        if SHELL_RUN in tools:
            bash_rules += [
                f"Bash({prefix}:*)"
                for prefix in dict.fromkeys(command_prefix(c) for c in invocation.shell_commands)
            ]
        if SHELL_GIT_READ in tools:
            bash_rules += [f"Bash({command}:*)" for command in GIT_READ_COMMANDS]
        if bash_rules:
            available.append("Bash")
            allowed += bash_rules

        if WEB_FETCH in tools:
            available.append("WebFetch")
            allowed.append("WebFetch")

        argv = [
            self._executable,
            "-p",
            "--model",
            invocation.model,
            "--output-format",
            "json",
            "--permission-mode",
            "dontAsk",
            "--add-dir",
            str(invocation.repo_root),
            "--tools",
            ",".join(available),
            "--allowedTools",
            ",".join(allowed),
            "--disallowedTools",
            ",".join([f"Bash({command}:*)" for command in ALWAYS_DENIED_GIT] + ["Bash(gh:*)"]),
        ]

        if invocation.instructions is not None:
            argv += ["--append-system-prompt-file", str(invocation.instructions)]
        if invocation.json_schema is not None:
            argv += ["--json-schema", json.dumps(invocation.json_schema)]
        if invocation.max_turns is not None:
            argv += ["--max-turns", str(invocation.max_turns)]

        argv += list(invocation.extra_args)

        return argv, self._endpoint_env(invocation), invocation.message

    def parse_output(self, stdout: str) -> str:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout.strip()

        if not isinstance(data, dict):
            return stdout.strip()

        if data.get("is_error"):
            raise AgentInvocationError(
                f"claude reported an error: {data.get('result') or data.get('subtype')}"
            )

        if data.get("structured_output") is not None:
            return json.dumps(data["structured_output"])

        return str(data.get("result", "")).strip()

    def failure_detail(self, stdout: str, stderr: str) -> str:
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return super().failure_detail(stdout, stderr)
        if isinstance(data, dict) and data.get("result"):
            return str(data["result"])
        return super().failure_detail(stdout, stderr)

    @staticmethod
    def _endpoint_env(invocation: AgentInvocation) -> dict[str, str]:
        endpoint = invocation.endpoint
        if endpoint is None:
            return {}
        env = dict(endpoint.env)
        if endpoint.kind in {"ollama", "anthropic"} and endpoint.base_url:
            env["ANTHROPIC_BASE_URL"] = endpoint.base_url
            env["ANTHROPIC_AUTH_TOKEN"] = endpoint.auth_token or "ollama"
            env["ANTHROPIC_API_KEY"] = ""
        return env

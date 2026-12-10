"""GitHub Copilot CLI driver (``copilot -p``)."""

from __future__ import annotations

from runtime.drivers.base import (
    ALWAYS_DENIED_GIT,
    FS_WRITE,
    GIT_READ_COMMANDS,
    SHELL_GIT_READ,
    SHELL_RUN,
    WEB_FETCH,
    AgentInvocation,
    Driver,
    command_prefix,
)


class CopilotCliDriver(Driver):
    """Run a role with ``copilot -p`` in silent, non-interactive mode.

    The role instructions are prepended to the prompt. Permissions are
    expressed with ``--allow-tool``/``--deny-tool`` rules (writes scoped to the
    invocation's ``write_scope`` paths), and the user is never asked
    (``--no-ask-user``). Local models are selected through the
    role's endpoint (Ollama discovery or a ``providers.json``).
    """

    name = "copilot-cli"
    executable = "copilot"

    def build_command(self, invocation: AgentInvocation) -> tuple[list[str], dict[str, str], str | None]:
        message = invocation.message
        if invocation.instructions is not None:
            role_text = invocation.instructions.read_text(encoding="utf-8")
            message = f"<role-instructions>\n{role_text.strip()}\n</role-instructions>\n\n{message}"

        argv = [
            self._executable,
            "-p",
            message,
            "--model",
            invocation.model,
            "--no-ask-user",
            "--silent",
            "--add-dir",
            str(invocation.repo_root),
        ]

        tools = invocation.tools
        if FS_WRITE not in tools:
            argv += ["--deny-tool", "write"]
        elif invocation.write_scope:
            # Copilot can scope writes to exact absolute paths. A directory (the
            # repository root for edit roles) grants every file beneath it.
            for path in invocation.write_scope:
                rule = f"{path.resolve()}/**" if path.is_dir() else str(path.resolve())
                argv += ["--allow-tool", f"write({rule})"]
        else:
            argv += ["--allow-tool", "write"]

        shell_rules: list[str] = []
        if SHELL_RUN in tools:
            # Copilot matches subcommands only for tools it knows (git, npm, ...);
            # other commands match by name, so allow each command name with ":*".
            shell_rules += [
                f"shell({name}:*)"
                for name in dict.fromkeys(command_prefix(c).split(" ", 1)[0] for c in invocation.shell_commands)
            ]
        if SHELL_GIT_READ in tools:
            shell_rules += [f"shell({command}:*)" for command in GIT_READ_COMMANDS]

        if shell_rules:
            for rule in shell_rules:
                argv += ["--allow-tool", rule]
            for command in ALWAYS_DENIED_GIT:
                argv += ["--deny-tool", f"shell({command})"]
            argv += ["--deny-tool", "shell(gh:*)"]
        else:
            argv += ["--deny-tool", "shell"]

        if WEB_FETCH in tools:
            argv.append("--allow-all-urls")

        argv += list(invocation.extra_args)

        return argv, self._endpoint_env(invocation), None

    def parse_output(self, stdout: str) -> str:
        return stdout.strip()

    @staticmethod
    def _endpoint_env(invocation: AgentInvocation) -> dict[str, str]:
        endpoint = invocation.endpoint
        if endpoint is None:
            return {}
        env = dict(endpoint.env)
        if endpoint.kind == "ollama" and endpoint.base_url:
            env["OLLAMA_HOST"] = endpoint.base_url
        if endpoint.kind == "copilot-providers" and endpoint.providers_config:
            env["COPILOT_PROVIDERS_CONFIG"] = endpoint.providers_config
        return env

"""Tests for agent-CLI drivers, the driver backend, and execution config."""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

import pytest
from runtime.backends.driver_backend import DriverBackend, extract_json_object
from runtime.drivers.base import (
    FS_READ,
    FS_WRITE,
    SHELL_RUN,
    WEB_FETCH,
    AgentInvocation,
    AgentInvocationError,
    Driver,
    DriverUnavailableError,
    Endpoint,
)
from runtime.drivers.claude_code import ClaudeCodeDriver
from runtime.drivers.config import ExecutionConfig, ExecutionConfigError, ScopeSettings
from runtime.drivers.copilot_cli import CopilotCliDriver

CONFIG = {
    "default_driver": "copilot-cli",
    "drivers": {
        "copilot-cli": {"models": {"planner": "claude-sonnet-5.5", "supervisor": "gpt-6-luna"}},
        "claude-code": {"models": {"planner": "opus", "coder": "sonnet"}},
    },
    "endpoints": {"local": {"kind": "ollama", "base_url": "http://127.0.0.1:11434"}},
    "roles": {"coder": {"driver": "claude-code", "model": "qwen3-coder:30b", "endpoint": "local"}},
    "verification": {"test_command": "make test", "lint_command": "make lint"},
}


def _invocation(tmp_path: Path, **overrides) -> AgentInvocation:
    fields = {
        "role": "planner",
        "model": "m",
        "message": "do it",
        "repo_root": tmp_path,
        "tools": frozenset({FS_READ}),
    }
    fields.update(overrides)
    return AgentInvocation(**fields)


def _fake_cli(tmp_path: Path, stdout: str, exit_code: int = 0) -> Path:
    """An executable that records argv/stdin/env and prints ``stdout``."""
    script = tmp_path / "fake-cli"
    record = tmp_path / "record.json"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"json.dump({{'argv': sys.argv[1:], 'stdin': sys.stdin.read(), "
        f"'ollama': os.environ.get('OLLAMA_HOST')}}, open({str(record)!r}, 'w'))\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_role_settings_use_overrides_and_driver_models():
    config = ExecutionConfig.from_dict(CONFIG)

    planner = config.role("planner")
    assert (planner.driver, planner.model, planner.endpoint) == ("copilot-cli", "claude-sonnet-5.5", None)

    coder = config.role("coder")
    assert (coder.driver, coder.model) == ("claude-code", "qwen3-coder:30b")
    assert coder.endpoint.base_url == "http://127.0.0.1:11434"

    # A CLI driver override replaces per-role drivers but keeps the role's model.
    assert config.with_driver("claude-code").role("planner").model == "opus"

    with pytest.raises(ExecutionConfigError, match="No model configured for role 'reviewer'"):
        config.role("reviewer")


def test_unknown_endpoint_and_strategy_are_rejected():
    with pytest.raises(ExecutionConfigError, match="unknown endpoint"):
        ExecutionConfig.from_dict({**CONFIG, "roles": {"planner": {"endpoint": "nope"}}}).role("planner")
    with pytest.raises(ExecutionConfigError, match="implement_strategy"):
        ExecutionConfig.from_dict({"implement_strategy": "batch"})


def test_copilot_argv_maps_tools_and_endpoint(tmp_path):
    instructions = tmp_path / "planner.md"
    instructions.write_text("# Planner\nPlan things.\n", encoding="utf-8")
    invocation = _invocation(
        tmp_path,
        instructions=instructions,
        tools=frozenset({FS_READ, FS_WRITE, SHELL_RUN, WEB_FETCH}),
        shell_commands=("make test", "jira2pr validate-artifact /x/plan.yaml --fix"),
        endpoint=Endpoint(kind="ollama", base_url="http://gpu:11434"),
    )
    argv, env, stdin = CopilotCliDriver().build_command(invocation)

    assert argv[:2] == ["copilot", "-p"]
    assert argv[2].startswith("<role-instructions>\n# Planner") and argv[2].endswith("do it")
    assert ["--allow-tool", "write"] == argv[argv.index("write") - 1 : argv.index("write") + 1]
    assert "shell(make:*)" in argv
    assert "shell(jira2pr:*)" in argv
    assert "shell(git push)" in argv and "shell(gh:*)" in argv
    assert "--allow-all-urls" in argv and "--no-ask-user" in argv
    assert env == {"OLLAMA_HOST": "http://gpu:11434"}
    assert stdin is None


def test_copilot_read_only_role_denies_write_and_shell(tmp_path):
    argv, _, _ = CopilotCliDriver().build_command(_invocation(tmp_path))
    assert ["--deny-tool", "write"] == argv[argv.index("write") - 1 : argv.index("write") + 1]
    assert ["--deny-tool", "shell"] == argv[-2:]


def test_claude_argv_uses_stdin_schema_and_anthropic_endpoint(tmp_path):
    invocation = _invocation(
        tmp_path,
        tools=frozenset({FS_READ, FS_WRITE, SHELL_RUN}),
        shell_commands=("uv run pytest -q", "/usr/bin/python3 -m jira2pr.cli verify-implementation"),
        json_schema={"type": "object"},
        endpoint=Endpoint(kind="ollama", base_url="http://localhost:11434"),
        max_turns=12,
    )
    argv, env, stdin = ClaudeCodeDriver().build_command(invocation)

    assert stdin == "do it"
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep,Edit,Write,Bash"
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert "Bash(uv run:*)" in allowed and "Bash(/usr/bin/python3:*)" in allowed
    assert "Bash(git push:*)" in argv[argv.index("--disallowedTools") + 1]
    assert json.loads(argv[argv.index("--json-schema") + 1]) == {"type": "object"}
    assert argv[argv.index("--max-turns") + 1] == "12"
    assert env["ANTHROPIC_BASE_URL"] == "http://localhost:11434"
    assert env["ANTHROPIC_API_KEY"] == ""


def test_claude_output_parsing():
    driver = ClaudeCodeDriver()
    assert driver.parse_output(json.dumps({"result": "done"})) == "done"
    assert json.loads(driver.parse_output(json.dumps({"result": "", "structured_output": {"a": 1}}))) == {"a": 1}
    with pytest.raises(AgentInvocationError, match="reported an error"):
        driver.parse_output(json.dumps({"is_error": True, "result": "rate limited"}))
    assert driver.failure_detail(json.dumps({"is_error": True, "result": "Not logged in"}), "") == "Not logged in"


def test_driver_runs_cli_and_reports_failures(tmp_path):
    ok = CopilotCliDriver(executable=str(_fake_cli(tmp_path, "all done\n")))
    invocation = _invocation(tmp_path, endpoint=Endpoint(kind="ollama", base_url="http://h:1"))
    assert ok.run(invocation).text == "all done"
    recorded = json.loads((tmp_path / "record.json").read_text())
    assert recorded["argv"][recorded["argv"].index("--model") + 1] == "m"
    assert recorded["ollama"] == "http://h:1"

    failing = CopilotCliDriver(executable=str(_fake_cli(tmp_path, "boom", exit_code=3)))
    with pytest.raises(AgentInvocationError, match="exited 3"):
        failing.run(invocation)

    with pytest.raises(DriverUnavailableError, match="on PATH"):
        CopilotCliDriver(executable="definitely-not-installed-cli").run(invocation)


def test_extract_json_object_accepts_fences_and_prose():
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('Here:\n```json\n{"a": 2}\n```') == {"a": 2}
    assert extract_json_object('Result {"a": 3} done') == {"a": 3}
    with pytest.raises(ValueError):
        extract_json_object("no json here")


class ScriptedDriver(Driver):
    name = "copilot-cli"
    executable = "unused"

    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)
        self.invocations: list[AgentInvocation] = []

    def build_command(self, invocation):
        raise NotImplementedError

    def parse_output(self, stdout):
        return stdout

    def run(self, invocation):
        self.invocations.append(invocation)
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(invocation)
        from runtime.drivers.base import InvocationResult

        return InvocationResult(text=reply, argv=(), duration_seconds=0)


SCHEMA = {"type": "object", "required": ["outcome", "reason"]}


def test_structured_output_is_re_asked_once(tmp_path):
    driver = ScriptedDriver(["I think it passes.", '{"outcome": "success", "reason": "ok"}'])
    backend = DriverBackend(ExecutionConfig.from_dict(CONFIG), drivers={"copilot-cli": driver})
    output = tmp_path / "decision.json"

    backend.produce_structured(
        role="supervisor",
        instructions=tmp_path / "supervisor.md",
        read_files=[],
        output_file=output,
        repo_root=tmp_path,
        json_schema=SCHEMA,
    )

    assert json.loads(output.read_text()) == {"outcome": "success", "reason": "ok"}
    assert len(driver.invocations) == 2
    assert "previous reply was rejected" in driver.invocations[1].message
    assert driver.invocations[0].tools == frozenset({FS_READ})


def test_artifact_prompt_includes_feedback_and_self_check(tmp_path):
    output = tmp_path / "plan.yaml"
    feedback = tmp_path / "plan-feedback.json"
    feedback.write_text("{}", encoding="utf-8")

    def write_artifact(invocation):
        output.write_text("version: 1\n", encoding="utf-8")
        return "wrote plan.yaml"

    driver = ScriptedDriver([write_artifact])
    backend = DriverBackend(ExecutionConfig.from_dict(CONFIG), drivers={"copilot-cli": driver})
    backend.produce_artifact(
        role="planner",
        instructions=tmp_path / "planner.md",
        read_files=[feedback],
        output_file=output,
        repo_root=tmp_path,
        extra_tools=frozenset({WEB_FETCH}),
    )

    invocation = driver.invocations[0]
    assert "A previous attempt was rejected" in invocation.message
    assert f"validate-artifact {output} --fix" in invocation.message
    assert invocation.shell_commands == (invocation.shell_commands[0],)
    assert invocation.tools == frozenset({FS_READ, FS_WRITE, SHELL_RUN, WEB_FETCH})
    assert invocation.model == "claude-sonnet-5.5"


def test_artifact_role_that_writes_nothing_fails(tmp_path):
    backend = DriverBackend(
        ExecutionConfig.from_dict(CONFIG),
        drivers={"copilot-cli": ScriptedDriver(["done"])},
    )
    with pytest.raises(AgentInvocationError, match="without writing"):
        backend.produce_artifact(
            role="planner",
            instructions=tmp_path / "planner.md",
            read_files=[],
            output_file=tmp_path / "plan.yaml",
            repo_root=tmp_path,
        )


def test_copilot_scopes_writes_to_write_scope(tmp_path):
    target = tmp_path / "plan.yaml"
    invocation = _invocation(tmp_path, tools=frozenset({FS_READ, FS_WRITE}), write_scope=(target,))
    argv, _, _ = CopilotCliDriver().build_command(invocation)
    assert f"write({target.resolve()})" in argv
    assert "write" not in argv


def test_login_failures_stop_the_run_instead_of_retrying(tmp_path):
    driver = ClaudeCodeDriver(
        executable=str(_fake_cli(tmp_path, json.dumps({"is_error": True, "result": "Not logged in · Please run /login"}), 1))
    )
    with pytest.raises(DriverUnavailableError, match="Not logged in"):
        driver.run(_invocation(tmp_path))


def test_copilot_grants_repo_wide_writes_for_a_directory_write_scope(tmp_path):
    invocation = _invocation(tmp_path, tools=frozenset({FS_READ, FS_WRITE}), write_scope=(tmp_path,))
    argv, _, _ = CopilotCliDriver().build_command(invocation)
    assert f"write({tmp_path.resolve()}/**)" in argv


def test_legacy_scope_limits_are_accepted_and_ignored():
    settings = ScopeSettings.from_dict({"max_unplanned_files": 3, "allow_lockfiles": False, "blocked_paths": ["m/*"]})
    assert settings == ScopeSettings(blocked_paths=("m/*",))

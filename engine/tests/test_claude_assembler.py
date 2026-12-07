"""End-to-end tests for the Claude Code platform adapter."""

from pathlib import Path

import yaml
from assembler.platforms.claude import ClaudeAssembler
from assembler.registry import CanonicalRegistry
from assembler.validator import validate
from assembler.writer import FileWriter

CANONICAL_DIR = Path(__file__).resolve().parent.parent.parent / "canonical"


def _assemble(tmp_path, check=False):
    reg = CanonicalRegistry.load(CANONICAL_DIR)
    validate(reg, "claude")
    writer = FileWriter(tmp_path, check=check)
    ClaudeAssembler().assemble(reg, writer)
    writer.finalize()
    return writer


def test_subagents_commands_and_core_generated(tmp_path):
    _assemble(tmp_path)

    coder = (tmp_path / ".claude/agents/coder.md").read_text()
    assert coder.startswith("---\nname: coder\n")
    assert "tools: Read, Grep, Glob, Edit, Write, Bash" in coder
    assert "model: sonnet" in coder

    supervisor = (tmp_path / ".claude/agents/supervisor.md").read_text()
    assert "tools: Read, Grep, Glob\n" in supervisor

    orchestrator = (tmp_path / ".claude/agents/orchestrator.md").read_text()
    assert "Task" in orchestrator.split("tools:", 1)[1].split("\n", 1)[0]

    assert "jira2pr run feature $ARGUMENTS" in (tmp_path / ".claude/commands/feature.md").read_text()
    assert "jira2pr next $ARGUMENTS" in (tmp_path / ".claude/commands/feature-steps.md").read_text()
    assert "How Agents Contribute to Code" in (tmp_path / "CLAUDE.md").read_text()

    config = yaml.safe_load((tmp_path / ".jira2pr/config/execution.yaml").read_text())
    assert config["default_driver"] == "claude-code"


def test_idempotent(tmp_path):
    _assemble(tmp_path)
    assert _assemble(tmp_path, check=True).all_ok

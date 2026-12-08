"""End-to-end tests for the runtime (headless) platform adapter."""

from pathlib import Path

import yaml
from assembler.platforms.runtime import RuntimeAssembler
from assembler.registry import CanonicalRegistry
from assembler.validator import validate
from assembler.writer import FileWriter

CANONICAL_DIR = Path(__file__).resolve().parent.parent.parent / "canonical"

# The runtime platform does not execute the orchestrator agent.
AGENT_SLUGS = ["supervisor", "jira-reader", "researcher", "planner", "coder", "reviewer", "pr-author"]


def _assemble(tmp_path):
    reg = CanonicalRegistry.load(CANONICAL_DIR)
    validate(reg, "runtime")
    writer = FileWriter(tmp_path)
    RuntimeAssembler().assemble(reg, writer)
    writer.finalize()
    return tmp_path


def test_generates_agent_bodies(tmp_path):
    out = _assemble(tmp_path)
    for slug in AGENT_SLUGS:
        assert (out / ".jira2pr/agents" / f"{slug}.md").exists()
    assert not (out / ".jira2pr/agents/orchestrator.md").exists()


def test_runtime_integrations_generated(tmp_path):
    out = _assemble(tmp_path)
    assert (out / ".jira2pr/runtime/integrations/jira.py").exists()


def test_no_legacy_backend_config_generated(tmp_path):
    out = _assemble(tmp_path)
    assert not (out / ".jira2pr/config/runtime.yaml").exists()
    assert not (out / ".jira2pr/runtime/backends").exists()


def test_execution_config_defaults_to_copilot_cli(tmp_path):
    out = _assemble(tmp_path)
    config = yaml.safe_load((out / ".jira2pr/config/execution.yaml").read_text())
    assert config["default_driver"] == "copilot-cli"
    assert config["implement_strategy"] == "plan"
    assert "orchestrator" not in config["drivers"]["copilot-cli"]["models"]
    assert config["drivers"]["claude-code"]["models"]["coder"]


def test_agent_bodies_inline_their_artifact_schema(tmp_path):
    out = _assemble(tmp_path)
    planner = (out / ".jira2pr/agents/planner.md").read_text()
    assert "## Output Schema" in planner
    assert "jira2pr validate-artifact" in planner
    assert "tasks:" in planner
    coder = (out / ".jira2pr/agents/coder.md").read_text()
    assert "## Output Schema" not in coder


def test_core_package_shared_with_copilot(tmp_path):
    out = _assemble(tmp_path)
    assert (out / ".jira2pr/workflows/feature.workflow.yaml").exists()
    assert (out / ".jira2pr/capabilities.yaml").exists()
    assert (out / ".jira2pr/state/workflow-state.template.yaml").exists()


def test_readme_generated(tmp_path):
    out = _assemble(tmp_path)
    assert (out / ".jira2pr/README.md").exists()


def test_idempotent(tmp_path):
    _assemble(tmp_path)
    reg = CanonicalRegistry.load(CANONICAL_DIR)
    writer = FileWriter(tmp_path, check=True)
    RuntimeAssembler().assemble(reg, writer)
    writer.finalize()
    assert writer.all_ok


def test_project_instructions_generated_at_root(tmp_path):
    out = _assemble(tmp_path)
    agents_file = out / "AGENTS.md"
    assert agents_file.exists()
    content = agents_file.read_text()
    assert "How Agents Contribute to Code" in content
    assert "### Agent Roster" in content


def test_orchestrator_excluded_from_runtime_roster(tmp_path):
    out = _assemble(tmp_path)
    content = (out / "AGENTS.md").read_text()
    # The executor drives headless runs, so the orchestrator is not listed.
    assert "| **orchestrator**" not in content
    # But other agents should still be there
    assert "| **coder**" in content
    assert "| **supervisor**" in content
    # The static prose can still mention the orchestrator (it explains Steps mode).
    # but the dynamic roster table should exclude it

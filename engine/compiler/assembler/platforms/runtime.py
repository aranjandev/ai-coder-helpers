"""RuntimeAssembler - the headless install shell.

The runtime platform installs only the platform-neutral ``.jira2pr/``
payload and ``AGENTS.md``. Workflows run with ``jira2pr run``: the Python
executor drives every state and runs each role through the agent-CLI driver
configured in ``.jira2pr/config/execution.yaml`` (Copilot CLI by default).

No workflow-engine Python is generated into the target repository, so
runtime behavior remains owned by the installed Jira2PR package.
"""

from __future__ import annotations

import typing

from assembler.base import PlatformAssembler
from assembler.core_package import assemble_core
from assembler.registry import CanonicalRegistry
from assembler.templates import execution_policy_vars, generate_agents_section
from assembler.writer import FileWriter

CORE_PREFIX = ".jira2pr"


RUNTIME_AGENTS_SECTION_LABELS: dict[str, str] = {
    "agents_dir": ".jira2pr/agents/",
    "agent_file_ext": ".md",
    "capability_field": "capability",
    "agent_definitions_note": (
        "Agent definitions live in `.jira2pr/agents/`. Each file is a plain "
        "Markdown system prompt with no frontmatter. Capability wiring is "
        "determined by `canonical/workflows/shared/workers.yaml`, while the "
        "driver, model and endpoint for each role are set in "
        "`.jira2pr/config/execution.yaml`."
    ),
}


class RuntimeAssembler(PlatformAssembler):
    """Assemble the Jira2PR runtime-driven platform package."""

    name = "runtime"
    default_driver = "copilot-cli"

    TEMPLATE_VARS: typing.ClassVar[dict[str, str]] = {
        "CORE_DIR": CORE_PREFIX,
    }

    def assemble(
        self,
        registry: CanonicalRegistry,
        writer: FileWriter,
    ) -> None:
        """Generate the runtime-driven Jira2PR package."""

        self.TEMPLATE_VARS = {
            **self.TEMPLATE_VARS,
            **execution_policy_vars(
                registry.execution_policy
            ),
        }

        assemble_core(
            registry,
            writer,
            self.name,
            self.runtime_root,
            default_driver=self.default_driver,
            substitute=self.substitute,
        )

        self._assemble_project_instructions(
            registry,
            writer,
        )

        self._assemble_readme(
            registry,
            writer,
        )

    # ------------------------------------------------------------------
    # Project instructions
    # ------------------------------------------------------------------

    def _assemble_project_instructions(
        self,
        registry: CanonicalRegistry,
        writer: FileWriter,
    ) -> None:
        """Generate the repository-level AGENTS.md file."""

        tpl = registry.project_instructions_tpl

        models = registry.driver_models(
            self.default_driver
        )

        start_marker = (
            "<!-- AGENTS_SECTION:AUTO_GENERATED -->"
        )

        tables_marker = (
            "<!-- AGENTS_SECTION:DYNAMIC_TABLES -->"
        )

        if tables_marker in tpl:
            dynamic_tables = generate_agents_section(
                registry,
                self.name,
                models=models,
                labels=RUNTIME_AGENTS_SECTION_LABELS,
                include_orchestrator=False,
            )

            content = tpl.replace(
                tables_marker,
                dynamic_tables,
            )

        elif start_marker in tpl:
            agents_section = generate_agents_section(
                registry,
                self.name,
                models=models,
                labels=RUNTIME_AGENTS_SECTION_LABELS,
                include_orchestrator=False,
            )

            content = tpl.replace(
                start_marker,
                start_marker
                + "\n"
                + agents_section,
            )

        else:
            content = tpl

        content = self.substitute(
            content
        )

        writer.put(
            "AGENTS.md",
            content,
        )

    # ------------------------------------------------------------------
    # README
    # ------------------------------------------------------------------

    def _assemble_readme(
        self,
        registry: CanonicalRegistry,
        writer: FileWriter,
    ) -> None:
        """Generate the runtime platform README when a template exists."""

        extras = registry.platform_extras_dir(
            self.name
        )

        if extras is None:
            return

        tpl_path = (
            extras
            / "README.md.tpl"
        )

        if not tpl_path.exists():
            return

        content = self.substitute(
            tpl_path.read_text(
                encoding="utf-8"
            )
        )

        writer.put(
            f"{CORE_PREFIX}/README.md",
            content,
        )

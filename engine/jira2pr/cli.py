"""jira2pr CLI - assemble platform packages and drive workflow execution.

Subcommands:
    init                   Generate a platform package (install shell + .jira2pr/).
    check                  Dry-run init; exit 1 if generated output would change.
    run                    Start a workflow; the executor runs every agent.
    resume                 Resume an in-progress workflow from persisted state.
    next                   Step protocol: print the next agent step as JSON.
    record                 Step protocol: validate and record the step's result.
    validate-artifact      Normalize and validate one workflow artifact.
    verify-implementation  Check scope, plan coverage, tests and lint.
    approve                Approve (or reject) a plan the workflow is waiting on.
    status                 Show the status of a workflow.
    list                   List all known workflow states in a target repository.
    clear-cache            Remove cached artifacts and state for a ticket.

Platforms are install shells: ``copilot`` (.github/), ``claude`` (.claude/)
and ``runtime`` (headless, AGENTS.md only). Every platform can run workflows.
Each role runs through the agent-CLI driver configured in
``.jira2pr/config/execution.yaml`` (``copilot-cli`` or ``claude-code``).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from assembler.platforms import PLATFORMS
from assembler.registry import CanonicalRegistry
from assembler.validator import CanonicalValidationError, validate
from assembler.writer import FileWriter

from runtime.logging_config import get_logger, setup_logging

logger = get_logger("cli")

DEFAULT_PLATFORM = "runtime"
DRIVER_CHOICES = ["copilot-cli", "claude-code", "mock"]

# Exit code when a run stops to wait for a human approval (not a failure).
EXIT_AWAITING_APPROVAL = 3

AUTO_APPROVE_HELP = (
    "Do not stop for human plan approval (for unattended runs). "
    "The bypass is recorded in the workflow state."
)


def _exit_code(state) -> int:
    if state.status == "completed":
        return 0
    if state.status == "awaiting_approval":
        return EXIT_AWAITING_APPROVAL
    return 1


def _default_canonical_dir() -> Path:
    """Locate canonical definitions from an install or development checkout."""

    bundled = (
        Path(__file__).resolve().parent
        / "_canonical"
    )

    if bundled.is_dir():
        return bundled

    dev_checkout = (
        Path(__file__).resolve().parent.parent.parent
        / "canonical"
    )

    if dev_checkout.is_dir():
        return dev_checkout

    raise SystemExit(
        "Could not locate canonical/ definitions. "
        "Pass --canonical-dir explicitly."
    )


def _resolve_canonical_dir(
    arg: str | None,
) -> Path:
    """Resolve the canonical definitions directory."""

    if arg:
        return Path(arg).resolve()

    return _default_canonical_dir()


def _load_and_validate(
    canonical_dir_arg: str | None,
    platform: str,
) -> CanonicalRegistry | None:
    """Load and validate canonical definitions for a platform."""

    registry = CanonicalRegistry.load(
        _resolve_canonical_dir(
            canonical_dir_arg
        )
    )

    for warning in registry.warnings:
        print(
            f"WARNING: {warning}",
            file=sys.stderr,
        )

    try:
        validate(
            registry,
            platform,
        )

    except CanonicalValidationError as exc:
        for error in exc.errors:
            print(
                f"ERROR: {error}",
                file=sys.stderr,
            )

        return None

    return registry


def cmd_init(
    args: argparse.Namespace,
) -> int:
    """Generate a platform-specific Jira2PR package."""

    registry = _load_and_validate(
        args.canonical_dir,
        args.platform,
    )

    if registry is None:
        return 1

    writer = FileWriter(
        Path(args.target_dir).resolve(),
        check=False,
    )

    PLATFORMS[
        args.platform
    ]().assemble(
        registry,
        writer,
    )

    writer.finalize()

    print(
        writer.summary()
    )

    return 0


def cmd_check(
    args: argparse.Namespace,
) -> int:
    """Check whether generated platform assets are up to date."""

    registry = _load_and_validate(
        args.canonical_dir,
        args.platform,
    )

    if registry is None:
        return 1

    writer = FileWriter(
        Path(args.target_dir).resolve(),
        check=True,
    )

    PLATFORMS[
        args.platform
    ]().assemble(
        registry,
        writer,
    )

    writer.finalize()

    print(
        writer.summary()
    )

    return (
        0
        if writer.all_ok
        else 1
    )


def _make_backend(
    project,
    driver: str | None,
    target_dir: Path,
):
    """Create the backend that runs workflow roles.

    ``driver`` overrides the default driver from execution.yaml for every
    role. ``mock`` runs offline with canned output.
    """

    if driver == "mock":
        from runtime.backends.mock import MockBackend

        return MockBackend()

    from runtime.backends.driver_backend import DriverBackend

    execution = project.execution
    if driver is not None:
        execution = execution.with_driver(driver)

    return DriverBackend(
        execution,
        log_dir=target_dir / ".jira2pr" / "logs" / "agents",
    )


def cmd_run(
    args: argparse.Namespace,
) -> int:
    """Start a workflow for a ticket."""

    from runtime.workflow.executor import WorkflowExecutor
    from runtime.workflow.loader import RuntimeProject

    target_dir = Path(
        args.target_dir
    ).resolve()

    log_level = (
        "DEBUG"
        if args.debug
        else "INFO"
    )

    setup_logging(
        log_dir=(
            target_dir
            / ".jira2pr"
            / "logs"
        ),
        log_level=log_level,
    )

    logger.info(
        "Starting workflow: %s for ticket: %s",
        args.workflow,
        args.ticket,
    )

    logger.debug(
        "Target directory: %s",
        target_dir,
    )

    logger.debug(
        "Driver override: %s",
        args.driver,
    )

    try:
        project = RuntimeProject.load(
            target_dir
        )

        logger.info(
            "Project loaded successfully"
        )

        backend = _make_backend(
            project,
            args.driver,
            target_dir,
        )

        executor = WorkflowExecutor(
            project,
            backend,
            auto_approve=args.auto_approve,
        )

        logger.info(
            "Executor initialized with backend: %s",
            backend.__class__.__name__,
        )

        state = executor.start(
            args.workflow,
            args.ticket,
        )

        logger.info(
            "Workflow completed with status: %s",
            state.status,
        )

        _print_state(
            state
        )

        return _exit_code(state)

    except Exception:
        logger.exception(
            "Workflow failed with exception"
        )

        return 1


def cmd_resume(
    args: argparse.Namespace,
) -> int:
    """Resume an in-progress workflow."""

    from runtime.workflow.executor import WorkflowExecutor
    from runtime.workflow.loader import RuntimeProject

    target_dir = Path(
        args.target_dir
    ).resolve()

    log_level = (
        "DEBUG"
        if args.debug
        else "INFO"
    )

    setup_logging(
        log_dir=(
            target_dir
            / ".jira2pr"
            / "logs"
        ),
        log_level=log_level,
    )

    logger.info(
        "Resuming workflow for ticket: %s",
        args.ticket,
    )

    logger.debug(
        "Target directory: %s",
        target_dir,
    )

    logger.debug(
        "Driver override: %s",
        args.driver,
    )

    try:
        project = RuntimeProject.load(
            target_dir
        )

        logger.info(
            "Project loaded successfully"
        )

        backend = _make_backend(
            project,
            args.driver,
            target_dir,
        )

        executor = WorkflowExecutor(
            project,
            backend,
            auto_approve=args.auto_approve,
        )

        logger.info(
            "Executor initialized with backend: %s",
            backend.__class__.__name__,
        )

        state = executor.resume(
            args.ticket
        )

        logger.info(
            "Workflow resumed and completed with status: %s",
            state.status,
        )

        _print_state(
            state
        )

        return _exit_code(state)

    except Exception:
        logger.exception(
            "Workflow resume failed with exception"
        )

        return 1


def _json_logging(target_dir: Path, debug: bool) -> None:
    """Log to a file and stderr so stdout carries only JSON."""

    setup_logging(
        log_dir=target_dir / ".jira2pr" / "logs",
        log_level="DEBUG" if debug else "WARNING",
        stream=sys.stderr,
    )


def _print_json(data: dict) -> None:
    print(json.dumps(data, indent=2))


def cmd_next(
    args: argparse.Namespace,
) -> int:
    """Print the next step for an external orchestrator."""

    from runtime.workflow.executor import WorkflowExecutor
    from runtime.workflow.loader import RuntimeProject
    from runtime.workflow.state_manager import StateManager

    target_dir = Path(args.target_dir).resolve()
    _json_logging(target_dir, args.debug)

    try:
        project = RuntimeProject.load(target_dir)
        executor = WorkflowExecutor(project, _make_backend(project, None, target_dir))

        if not StateManager(project.core_dir).exists(args.ticket):
            if not args.workflow:
                raise SystemExit(
                    f"No workflow state for {args.ticket}. Pass --workflow to start one."
                )
            executor.create(args.workflow, args.ticket)

        _print_json(executor.next_action(args.ticket))
        return 0

    except Exception as exc:
        logger.exception("next failed")
        _print_json({"action": "error", "error": str(exc)})
        return 1


def cmd_record(
    args: argparse.Namespace,
) -> int:
    """Validate, evaluate and record the current step."""

    from runtime.workflow.executor import WorkflowExecutor
    from runtime.workflow.loader import RuntimeProject

    target_dir = Path(args.target_dir).resolve()
    _json_logging(target_dir, args.debug)

    try:
        project = RuntimeProject.load(target_dir)
        executor = WorkflowExecutor(
            project,
            _make_backend(project, args.driver, target_dir),
            auto_approve=args.auto_approve,
        )
        _print_json(
            executor.record(
                args.ticket,
                external_supervisor=args.supervisor == "external",
            )
        )
        return 0

    except Exception as exc:
        logger.exception("record failed")
        _print_json({"outcome": "error", "error": str(exc)})
        return 1


def _git_toplevel(start: Path) -> Path:
    import subprocess

    result = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return Path(result.stdout.strip())
    return start


def cmd_validate_artifact(
    args: argparse.Namespace,
) -> int:
    """Validate one artifact; print OK or the errors."""

    from runtime.artifacts.normalizer import normalize_artifact
    from runtime.artifacts.validator import ArtifactValidationError, validate_artifact

    path = Path(args.path).resolve()
    repo_root = (
        Path(args.repo_root).resolve()
        if args.repo_root
        else _git_toplevel(path.parent if path.parent.is_dir() else Path.cwd())
    )

    try:
        if args.fix and path.is_file() and normalize_artifact(path):
            print(f"FIXED: removed wrapping from {path.name}")
        validate_artifact(
            path,
            repo_root=repo_root,
            check_plan_targets=not args.implemented,
        )
    except ArtifactValidationError as exc:
        print(f"ERROR: {path.name}: {exc}")
        return 1

    print(f"OK: {path.name}")
    return 0


def cmd_verify_implementation(
    args: argparse.Namespace,
) -> int:
    """Run the deterministic implementation checks and print a JSON report."""

    from runtime.workflow.loader import RuntimeProject
    from runtime.workflow.state_manager import StateManager
    from runtime.workflow.verification import verify_implementation

    target_dir = Path(args.target_dir).resolve()
    _json_logging(target_dir, args.debug)

    try:
        project = RuntimeProject.load(target_dir)
        ticket = args.ticket
        if ticket is None:
            in_progress = [
                key
                for key in _state_keys(project.state_dir())
                if StateManager(project.core_dir).load(key).status == "active"
            ]
            if len(in_progress) != 1:
                raise SystemExit(
                    "Pass a ticket key: found "
                    f"{len(in_progress)} in-progress workflows ({', '.join(in_progress) or 'none'})."
                )
            ticket = in_progress[0]

        report = verify_implementation(
            project,
            ticket,
            run_commands=not args.scope_only,
            scope_settings=project.execution.scope,
        )
        _print_json({"ticket": ticket, **report.to_dict()})
        return 0 if report.passed else 1

    except Exception as exc:
        logger.exception("verify-implementation failed")
        _print_json({"passed": False, "error": str(exc)})
        return 1


def _state_keys(state_dir: Path) -> list[str]:
    if not state_dir.is_dir():
        return []
    return sorted(
        path.stem
        for path in state_dir.glob("*.yaml")
        if not path.name.endswith(".template.yaml")
    )


def cmd_approve(
    args: argparse.Namespace,
) -> int:
    """Approve or reject the plan a workflow is waiting on."""

    from runtime.workflow.approval import ApprovalError
    from runtime.workflow.executor import WorkflowExecutor
    from runtime.workflow.loader import RuntimeProject

    target_dir = Path(args.target_dir).resolve()

    setup_logging(
        log_dir=target_dir / ".jira2pr" / "logs",
        log_level="DEBUG" if args.debug else "INFO",
    )

    try:
        project = RuntimeProject.load(target_dir)
        executor = WorkflowExecutor(project, _make_backend(project, "mock", target_dir))

        if args.reject:
            executor.reject(args.ticket, args.feedback or "")
            print(
                f"Rejected. {args.ticket} returns to the planner with your feedback.\n"
                f"Continue with: jira2pr resume {args.ticket}"
            )
        else:
            if args.feedback:
                print("--feedback is only used with --reject.", file=sys.stderr)
                return 1
            executor.approve(args.ticket)
            print(
                f"Approved. Continue with: jira2pr resume {args.ticket}"
            )

        return 0

    except (ApprovalError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    except Exception:
        logger.exception("approve failed")
        return 1


def cmd_status(
    args: argparse.Namespace,
) -> int:
    """Show workflow state for a ticket."""

    from runtime.workflow.loader import RuntimeProject
    from runtime.workflow.state_manager import StateManager

    target_dir = Path(
        args.target_dir
    ).resolve()

    log_level = (
        "DEBUG"
        if args.debug
        else "INFO"
    )

    setup_logging(
        log_dir=(
            target_dir
            / ".jira2pr"
            / "logs"
        ),
        log_level=log_level,
    )

    logger.info(
        "Getting status for ticket: %s",
        args.ticket,
    )

    try:
        project = RuntimeProject.load(
            target_dir
        )

        state = StateManager(
            project.core_dir
        ).load(
            args.ticket
        )

        logger.info(
            "Status retrieved: %s",
            state.status,
        )

        _print_state(
            state
        )

        return 0

    except Exception:
        logger.exception(
            "Failed to get status"
        )

        return 1


def cmd_list(
    args: argparse.Namespace,
) -> int:
    """List tickets with persisted workflow state."""

    from runtime.workflow.loader import RuntimeProject
    from runtime.workflow.state_manager import TICKET_KEY_RE

    target_dir = Path(
        args.target_dir
    ).resolve()

    log_level = (
        "DEBUG"
        if args.debug
        else "INFO"
    )

    setup_logging(
        log_dir=(
            target_dir
            / ".jira2pr"
            / "logs"
        ),
        log_level=log_level,
    )

    logger.info(
        "Listing all known workflows"
    )

    try:
        project = RuntimeProject.load(
            target_dir
        )

        state_dir = project.state_dir()

        if state_dir.is_dir():
            tickets = sorted(
                path.stem
                for path in state_dir.glob("*.yaml")
                if TICKET_KEY_RE.match(
                    path.stem
                )
            )
        else:
            tickets = []

        logger.info(
            "Found %d workflow(s)",
            len(tickets),
        )

        if not tickets:
            print(
                "No workflows found."
            )

            return 0

        for ticket in tickets:
            print(
                ticket
            )

        return 0

    except Exception:
        logger.exception(
            "Failed to list workflows"
        )

        return 1


def cmd_clear_cache(
    args: argparse.Namespace,
) -> int:
    """Remove cached artifacts and state for a ticket."""

    import shutil

    from runtime.workflow.loader import RuntimeProject

    target_dir = Path(
        args.target_dir
    ).resolve()

    ticket = args.ticket.upper()

    log_level = (
        "DEBUG"
        if args.debug
        else "INFO"
    )

    setup_logging(
        log_dir=(
            target_dir
            / ".jira2pr"
            / "logs"
        ),
        log_level=log_level,
    )

    logger.info(
        "Clearing cache for ticket: %s",
        ticket,
    )

    try:
        project = RuntimeProject.load(
            target_dir
        )
        core_dir = project.core_dir
        state_dir = project.state_dir()

        # Paths to remove
        paths_to_remove: list[Path] = []

        def find_ticket_paths(parent_dir: Path) -> list[Path]:
            if not parent_dir.is_dir():
                return []
            prefixes = (
                f"{ticket}.",
                f"{ticket}-",
                f"{ticket}_",
            )
            matched = []
            for item in parent_dir.iterdir():
                name_upper = item.name.upper()
                if name_upper == ticket or name_upper.startswith(prefixes):
                    matched.append(item)
            return sorted(matched)

        # Remove artifacts/TICKET (directory and matching files)
        artifacts_dir = core_dir / "artifacts"
        paths_to_remove.extend(find_ticket_paths(artifacts_dir))

        # Remove context/TICKET (directory and matching files)
        context_dir = core_dir / "context"
        paths_to_remove.extend(find_ticket_paths(context_dir))

        # Remove state/TICKET.yaml and matching state files
        paths_to_remove.extend(find_ticket_paths(state_dir))

        if not paths_to_remove:
            print(
                f"No cached artifacts found for {ticket}."
            )

            logger.info(
                "No cached artifacts found for ticket: %s",
                ticket,
            )

            return 0

        # Display what will be removed
        print(
            f"\n⚠️  WARNING: About to remove cached artifacts for {ticket}:"
        )

        total_files = 0
        for path in paths_to_remove:
            if path.is_dir():
                files = sorted(f for f in path.rglob("*") if f.is_file())
                if files:
                    print(
                        f"   📁 {path.relative_to(target_dir)}/ ({len(files)} file(s)):"
                    )
                    for file_path in files:
                        print(
                            f"       - {file_path.relative_to(target_dir)}"
                        )
                    total_files += len(files)
                else:
                    print(
                        f"   📁 {path.relative_to(target_dir)}/ (empty directory)"
                    )
                    total_files += 1
            else:
                print(
                    f"   📄 {path.relative_to(target_dir)}"
                )
                total_files += 1

        print(
            f"\n📊 Total items to remove: {total_files}"
        )

        print(
            "\n📝 NOTE: This only removes .jira2pr cache artifacts, "
            "NOT actual changes made to the repository."
        )

        print()

        # Ask for confirmation
        response = input(
            f"Are you sure you want to clear cache for {ticket}? "
            "(yes/no): "
        ).strip().lower()

        if response not in ("yes", "y"):
            print(
                "Cache clear cancelled."
            )

            logger.info(
                "Cache clear cancelled by user for ticket: %s",
                ticket,
            )

            return 0

        # Remove the files
        removed_count = 0

        for path in paths_to_remove:
            try:
                if path.is_file():
                    path.unlink()
                    removed_count += 1
                    logger.info("Removed: %s", path)
                elif path.is_dir():
                    count = sum(1 for f in path.rglob("*") if f.is_file())
                    shutil.rmtree(path)
                    removed_count += count if count > 0 else 1
                    logger.info("Removed directory: %s", path)

            except OSError as exc:
                logger.warning(
                    "Failed to remove %s: %s",
                    path,
                    exc,
                )

                print(
                    f"⚠️  Failed to remove {path.relative_to(target_dir)}: {exc}",
                    file=sys.stderr,
                )

        print(
            f"\n✅ Successfully cleared cache for {ticket} "
            f"({removed_count} item(s) removed)."
        )

        logger.info(
            "Cache cleared for ticket %s (%d items removed)",
            ticket,
            removed_count,
        )

        return 0

    except Exception:
        logger.exception(
            "Failed to clear cache"
        )

        print(
            "❌ Error clearing cache. See logs for details.",
            file=sys.stderr,
        )

        return 1


def _print_state(
    state,
) -> None:
    """Print workflow state in a concise human-readable form."""

    print(
        f"workflow:       {state.workflow}"
    )

    print(
        f"work_item:      {state.work_item}"
    )

    print(
        f"status:         {state.status}"
    )

    print(
        f"current_state:  {state.current_state}"
    )

    print(
        f"retry_counts:   {state.retry_counts}"
    )

    if state.status == "awaiting_approval":
        approval = state.metadata.get("approval") or {}
        print(
            f"awaiting:       approval of {approval.get('artifact', 'the plan')}"
        )
        if approval.get("reason"):
            print(f"reason:         {approval['reason']}")
        print(
            f"  approve:      jira2pr approve {state.work_item}\n"
            f"  reject:       jira2pr approve {state.work_item} --reject "
            '--feedback "<what to change>"\n'
            f"  then:         jira2pr resume {state.work_item}"
        )

    print(
        "history:"
    )

    for entry in state.history:
        print(
            f"  - {entry['state']} "
            f"(attempt {entry['attempt']}): "
            f"{entry['outcome']}"
        )


def build_parser() -> argparse.ArgumentParser:
    """Build the Jira2PR command-line parser."""

    parser = argparse.ArgumentParser(
        prog="jira2pr",
        description=(
            "jira2pr - JIRA ticket to Pull Request, "
            "multi-agent, multi-platform."
        ),
    )

    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging.",
    )

    sub = parser.add_subparsers(
        dest="command",
        required=True,
    )

    # --------------------------------------------------------------
    # init
    # --------------------------------------------------------------

    p_init = sub.add_parser(
        "init",
        help="Generate a platform-specific Jira2PR package.",
    )

    p_init.add_argument(
        "--platform",
        default=DEFAULT_PLATFORM,
        choices=list(PLATFORMS.keys()),
        help=(
            "Target platform to generate "
            f"(default: {DEFAULT_PLATFORM})."
        ),
    )

    p_init.add_argument(
        "--target-dir",
        default=".",
    )

    p_init.add_argument(
        "--canonical-dir",
        default=None,
    )

    p_init.set_defaults(
        func=cmd_init
    )

    # --------------------------------------------------------------
    # check
    # --------------------------------------------------------------

    p_check = sub.add_parser(
        "check",
        help="Dry-run init; exit 1 if generated output would change.",
    )

    p_check.add_argument(
        "--platform",
        default=DEFAULT_PLATFORM,
        choices=list(PLATFORMS.keys()),
        help=(
            "Target platform to check "
            f"(default: {DEFAULT_PLATFORM})."
        ),
    )

    p_check.add_argument(
        "--target-dir",
        default=".",
    )

    p_check.add_argument(
        "--canonical-dir",
        default=None,
    )

    p_check.set_defaults(
        func=cmd_check
    )

    # --------------------------------------------------------------
    # run
    # --------------------------------------------------------------

    p_run = sub.add_parser(
        "run",
        help="Start a runtime-driven workflow for a ticket.",
    )

    p_run.add_argument(
        "workflow"
    )

    p_run.add_argument(
        "ticket"
    )

    p_run.add_argument(
        "--driver",
        default=None,
        choices=DRIVER_CHOICES,
        help=(
            "Run every role on this driver instead of the roles configured "
            "in .jira2pr/config/execution.yaml. 'mock' runs offline."
        ),
    )

    p_run.add_argument(
        "--auto-approve",
        action="store_true",
        help=AUTO_APPROVE_HELP,
    )

    p_run.add_argument(
        "--target-dir",
        default=".",
    )

    p_run.set_defaults(
        func=cmd_run
    )

    # --------------------------------------------------------------
    # resume
    # --------------------------------------------------------------

    p_resume = sub.add_parser(
        "resume",
        help="Resume an in-progress runtime workflow.",
    )

    p_resume.add_argument(
        "ticket"
    )

    p_resume.add_argument(
        "--driver",
        default=None,
        choices=DRIVER_CHOICES,
        help=(
            "Run every role on this driver instead of the roles configured "
            "in .jira2pr/config/execution.yaml. 'mock' runs offline."
        ),
    )

    p_resume.add_argument(
        "--auto-approve",
        action="store_true",
        help=AUTO_APPROVE_HELP,
    )

    p_resume.add_argument(
        "--target-dir",
        default=".",
    )

    p_resume.set_defaults(
        func=cmd_resume
    )

    # --------------------------------------------------------------
    # next / record (step protocol)
    # --------------------------------------------------------------

    p_next = sub.add_parser(
        "next",
        help="Print the next workflow step as JSON (for IDE orchestrators).",
    )
    p_next.add_argument("ticket")
    p_next.add_argument(
        "--workflow",
        default=None,
        help="Create the workflow state for this workflow if the ticket has none.",
    )
    p_next.add_argument("--target-dir", default=".")
    p_next.set_defaults(func=cmd_next)

    p_record = sub.add_parser(
        "record",
        help="Validate, evaluate and record the step returned by `next`.",
    )
    p_record.add_argument("ticket")
    p_record.add_argument(
        "--supervisor",
        choices=["external", "driver"],
        default="external",
        help=(
            "'external' (default): return an evaluate step for the orchestrator's "
            "supervisor agent. 'driver': run the supervisor through the configured driver."
        ),
    )
    p_record.add_argument("--driver", default=None, choices=DRIVER_CHOICES)
    p_record.add_argument("--auto-approve", action="store_true", help=AUTO_APPROVE_HELP)
    p_record.add_argument("--target-dir", default=".")
    p_record.set_defaults(func=cmd_record)

    # --------------------------------------------------------------
    # validate-artifact / verify-implementation
    # --------------------------------------------------------------

    p_validate = sub.add_parser(
        "validate-artifact",
        help="Validate a workflow artifact (plan.yaml, review.md, ...).",
    )
    p_validate.add_argument("path")
    p_validate.add_argument(
        "--fix",
        action="store_true",
        help="First remove wrapping the validator can fix safely (outer fences, preamble).",
    )
    p_validate.add_argument(
        "--repo-root",
        default=None,
        help="Repository root for plan.yaml path checks (default: git top level).",
    )
    p_validate.add_argument(
        "--implemented",
        action="store_true",
        help="plan.yaml only: skip target existence checks after implementation started.",
    )
    p_validate.set_defaults(func=cmd_validate_artifact)

    p_verify = sub.add_parser(
        "verify-implementation",
        help="Check plan scope, untouched tasks, tests and lint for a ticket.",
    )
    p_verify.add_argument(
        "ticket",
        nargs="?",
        default=None,
        help="Ticket key (default: the only in-progress workflow).",
    )
    p_verify.add_argument(
        "--scope-only",
        action="store_true",
        help="Skip the test and lint commands.",
    )
    p_verify.add_argument("--target-dir", default=".")
    p_verify.set_defaults(func=cmd_verify_implementation)

    # --------------------------------------------------------------
    # approve
    # --------------------------------------------------------------

    p_approve = sub.add_parser(
        "approve",
        help="Approve (or --reject) the plan a workflow is waiting on.",
    )
    p_approve.add_argument("ticket")
    p_approve.add_argument(
        "--reject",
        action="store_true",
        help="Send the plan back to the planner. Requires --feedback.",
    )
    p_approve.add_argument(
        "--feedback",
        default=None,
        help="What the planner must change (with --reject).",
    )
    p_approve.add_argument("--target-dir", default=".")
    p_approve.set_defaults(func=cmd_approve)

    # --------------------------------------------------------------
    # status
    # --------------------------------------------------------------

    p_status = sub.add_parser(
        "status",
        help="Show the status of a workflow.",
    )

    p_status.add_argument(
        "ticket"
    )

    p_status.add_argument(
        "--target-dir",
        default=".",
    )

    p_status.set_defaults(
        func=cmd_status
    )

    # --------------------------------------------------------------
    # list
    # --------------------------------------------------------------

    p_list = sub.add_parser(
        "list",
        help="List all known workflow states.",
    )

    p_list.add_argument(
        "--target-dir",
        default=".",
    )

    p_list.set_defaults(
        func=cmd_list
    )

    # --------------------------------------------------------------
    # clear-cache
    # --------------------------------------------------------------

    p_clear_cache = sub.add_parser(
        "clear-cache",
        help="Remove cached artifacts and state for a ticket.",
    )

    p_clear_cache.add_argument(
        "ticket",
        help="Ticket key (e.g., PROJ-123).",
    )

    p_clear_cache.add_argument(
        "--target-dir",
        default=".",
    )

    p_clear_cache.set_defaults(
        func=cmd_clear_cache
    )

    return parser


def main(
    argv: list[str] | None = None,
) -> None:
    """CLI entry point."""

    args = build_parser().parse_args(
        argv
    )

    sys.exit(
        args.func(args)
    )


if __name__ == "__main__":
    main()
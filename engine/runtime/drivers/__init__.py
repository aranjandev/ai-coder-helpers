"""Agent-CLI drivers. See ``base.py`` for the contract."""

from __future__ import annotations

from pathlib import Path

from runtime.drivers.base import Driver, DriverUnavailableError
from runtime.drivers.claude_code import ClaudeCodeDriver
from runtime.drivers.copilot_cli import CopilotCliDriver

DRIVERS: dict[str, type[Driver]] = {
    CopilotCliDriver.name: CopilotCliDriver,
    ClaudeCodeDriver.name: ClaudeCodeDriver,
}


def create_driver(name: str, *, log_dir: Path | None = None, executable: str | None = None) -> Driver:
    try:
        driver_cls = DRIVERS[name]
    except KeyError as exc:
        raise DriverUnavailableError(
            f"Unknown driver '{name}'. Available: {sorted(DRIVERS)}"
        ) from exc
    return driver_cls(log_dir=log_dir, executable=executable)

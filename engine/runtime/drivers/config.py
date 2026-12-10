"""Execution configuration: which driver, model and endpoint run each role.

Loaded from ``.jira2pr/config/execution.yaml``::

    default_driver: copilot-cli
    implement_strategy: plan          # plan | task
    timeout_seconds: 1800
    drivers:
      copilot-cli:
        models: {planner: claude-sonnet-5.5, coder: claude-haiku-5.5, ...}
        extra_args: []
      claude-code:
        models: {...}
    endpoints:
      local-ollama: {kind: ollama, base_url: http://127.0.0.1:11434}
    roles:                            # optional per-role overrides
      coder: {driver: copilot-cli, model: qwen3-coder:30b, endpoint: local-ollama}
    verification:
      test_command: make test
      lint_command: make lint
      lint_fix_command: ""
    scope:
      blocked_paths: []               # extra globs always reverted, e.g. ["migrations/*"]
      # Changes outside plan.yaml are recorded for the reviewer, never limited.

A role override may set any of ``driver``, ``model``, ``endpoint``,
``max_turns`` and ``timeout_seconds``. When ``model`` is omitted, the
driver's ``models`` map supplies it.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from runtime.drivers.base import DEFAULT_TIMEOUT_SECONDS, Endpoint
from runtime.logging_config import get_logger

logger = get_logger("drivers.config")

IMPLEMENT_STRATEGIES = frozenset({"plan", "task"})
# Scope keys from earlier releases, which now have no effect.
LEGACY_SCOPE_KEYS = ("max_unplanned_files", "allow_lockfiles")


class ExecutionConfigError(ValueError):
    """Raised when execution.yaml is incomplete or inconsistent."""


@dataclass(frozen=True)
class RoleSettings:
    role: str
    driver: str
    model: str
    endpoint: Endpoint | None = None
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    max_turns: int | None = None
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScopeSettings:
    """Which changes outside plan.yaml are always reverted.

    Changes outside the plan are recorded for the reviewer, not limited.
    """

    blocked_paths: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict | None) -> ScopeSettings:
        raw = raw or {}
        for legacy in LEGACY_SCOPE_KEYS:
            if legacy in raw:
                logger.warning(
                    "execution.yaml scope.%s is no longer used: changes outside plan.yaml "
                    "are recorded for review, not limited",
                    legacy,
                )
        blocked = raw.get("blocked_paths") or []
        if not isinstance(blocked, list):
            raise ExecutionConfigError("scope.blocked_paths must be a list of glob patterns")
        return cls(blocked_paths=tuple(str(pattern) for pattern in blocked))


@dataclass
class ExecutionConfig:
    default_driver: str = "copilot-cli"
    implement_strategy: str = "plan"
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS
    drivers: dict[str, dict] = field(default_factory=dict)
    endpoints: dict[str, Endpoint] = field(default_factory=dict)
    roles: dict[str, dict] = field(default_factory=dict)
    verification: dict[str, str] = field(default_factory=dict)
    scope: ScopeSettings = field(default_factory=ScopeSettings)

    @classmethod
    def from_dict(cls, raw: dict | None) -> ExecutionConfig:
        raw = raw or {}

        strategy = raw.get("implement_strategy", "plan")
        if strategy not in IMPLEMENT_STRATEGIES:
            raise ExecutionConfigError(
                f"implement_strategy must be one of {sorted(IMPLEMENT_STRATEGIES)}, got {strategy!r}"
            )

        endpoints = {
            name: Endpoint(
                kind=spec.get("kind"),
                base_url=spec.get("base_url"),
                auth_token=spec.get("auth_token"),
                providers_config=spec.get("providers_config"),
                env={str(k): str(v) for k, v in (spec.get("env") or {}).items()},
            )
            for name, spec in (raw.get("endpoints") or {}).items()
        }

        return cls(
            default_driver=raw.get("default_driver", "copilot-cli"),
            implement_strategy=strategy,
            timeout_seconds=int(raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)),
            drivers=dict(raw.get("drivers") or {}),
            endpoints=endpoints,
            roles=dict(raw.get("roles") or {}),
            verification={
                key: str(value or "")
                for key, value in (raw.get("verification") or {}).items()
            },
            scope=ScopeSettings.from_dict(raw.get("scope")),
        )

    def with_driver(self, driver: str) -> ExecutionConfig:
        """Return a copy whose default driver is ``driver`` (CLI override)."""
        return ExecutionConfig(
            default_driver=driver,
            implement_strategy=self.implement_strategy,
            timeout_seconds=self.timeout_seconds,
            drivers=self.drivers,
            endpoints=self.endpoints,
            roles={
                role: {key: value for key, value in spec.items() if key != "driver"}
                for role, spec in self.roles.items()
            },
            verification=self.verification,
            scope=self.scope,
        )

    def role(self, role: str) -> RoleSettings:
        override = self.roles.get(role) or {}
        driver = override.get("driver", self.default_driver)
        driver_config = self.drivers.get(driver) or {}

        model = override.get("model") or (driver_config.get("models") or {}).get(role)
        if not model:
            raise ExecutionConfigError(
                f"No model configured for role '{role}' on driver '{driver}'. "
                f"Set drivers.{driver}.models.{role} or roles.{role}.model in execution.yaml."
            )

        endpoint = None
        endpoint_name = override.get("endpoint")
        if endpoint_name is not None:
            try:
                endpoint = self.endpoints[endpoint_name]
            except KeyError as exc:
                raise ExecutionConfigError(
                    f"Role '{role}' uses unknown endpoint '{endpoint_name}'"
                ) from exc

        return RoleSettings(
            role=role,
            driver=driver,
            model=str(model),
            endpoint=endpoint,
            timeout_seconds=int(override.get("timeout_seconds", self.timeout_seconds)),
            max_turns=override.get("max_turns"),
            extra_args=tuple(driver_config.get("extra_args") or ()),
        )

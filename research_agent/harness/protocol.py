"""Configuration, task, and result types shared by research harnesses."""

import asyncio
import math
import os
import shlex
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePath
from typing import Any, TypeVar

from research_agent.diagnostics import credential_pattern, redact

DEFAULT_HARNESS = "builtin"
AUTO_HARNESS = "auto"
KNOWN_HARNESSES = ("builtin", "claude-code", "codex", "pi", "openharness")
HARNESS_ALIASES = {
    "default": "builtin",
    "claude": "claude-code",
    "claude_code": "claude-code",
    "codex-cli": "codex",
    "codex_cli": "codex",
    "pi-agent": "pi",
    "pi_agent": "pi",
    "pi-coding-agent": "pi",
    "open-harness": "openharness",
    "open_harness": "openharness",
}
HARNESS_BINARIES = {
    "claude-code": ("claude",),
    "codex": ("codex",),
    "pi": ("pi", "pi-coding-agent"),
    "openharness": ("openharness",),
}


class HarnessError(RuntimeError):
    """Base error for harness operations."""


class HarnessUnavailableError(HarnessError):
    """The selected harness cannot be used in the current environment."""


class HarnessExecutionError(HarnessError):
    """A harness failed while executing a task."""

    def __init__(
        self,
        message: str,
        *,
        harness_name: str,
        exit_code: int | None = None,
        partial_output: str = "",
    ) -> None:
        super().__init__(message)
        self.harness_name: str = harness_name
        self.exit_code: int | None = exit_code
        self.partial_output: str = partial_output


def _json_value(value: Any) -> Any:
    if isinstance(value, PurePath):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Harness data must contain finite numbers.")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise TypeError(f"Unsupported harness data type: {type(value).__name__}.")


class _Serializable:
    def to_dict(self) -> dict[str, Any]:
        """Serialize the data for transport, including any private configuration."""
        return _json_value(asdict(self))


@dataclass
class HarnessCapabilities(_Serializable):
    supports_streaming: bool = False
    supports_mcp: bool = False
    supports_skills: bool = False
    supports_resume: bool = False
    supports_token_usage: bool = False
    supports_local_sandbox: bool = True
    supports_docker: bool = False


@dataclass
class HarnessConfig(_Serializable):
    harness: str = DEFAULT_HARNESS
    model: str | None = None
    provider: str | None = None
    workplace: Path | None = None
    timeout_seconds: float | None = None
    max_turns: int | None = None
    binary: str | None = None
    extra_args: tuple[str, ...] = ()
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    skill_paths: tuple[Path, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HarnessConfig":
        from .registry import resolve_harness_name

        env = os.environ if env is None else env
        return cls._from_env(env, resolve_harness_name(env=env))

    @classmethod
    def _from_env(cls, env: Mapping[str, str], harness: str) -> "HarnessConfig":
        try:
            extra_args = tuple(shlex.split(env.get("HARNESS_ARGS", "")))
        except ValueError:
            raise ValueError("HARNESS_ARGS must use valid shell quoting.") from None

        return cls(
            harness=harness,
            model=env.get("HARNESS_MODEL", "").strip() or None,
            provider=env.get("LLM_PROVIDER", "").strip() or None,
            binary=env.get("HARNESS_BIN", "").strip() or None,
            extra_args=extra_args,
            timeout_seconds=_positive_setting(env, "HARNESS_TIMEOUT", float),
            max_turns=_positive_setting(env, "HARNESS_MAX_TURNS", int),
        )


_Number = TypeVar("_Number", int, float)


def _positive_setting(
    env: Mapping[str, str], name: str, parse: type[_Number]
) -> _Number | None:
    raw = env.get(name, "").strip()
    if not raw:
        return None
    try:
        value = parse(raw)
    except ValueError:
        value = None
    if (
        value is None
        or value <= 0
        or (isinstance(value, float) and not math.isfinite(value))
    ):
        requirement = (
            "a positive integer" if parse is int else "a positive finite number"
        )
        raise ValueError(f"{name} must be {requirement}.")
    return value


@dataclass
class HarnessTask(_Serializable):
    prompt: str
    stage: str = "research"
    system_prompt: str | None = None
    working_dir: Path | None = None
    context: dict[str, Any] = field(default_factory=dict)
    expected_artifacts: tuple[str, ...] = ()
    timeout_seconds: float | None = None
    resume_session_id: str | None = None


def _utc_timestamp() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class HarnessEvent(_Serializable):
    kind: str
    harness: str
    timestamp: str = field(default_factory=_utc_timestamp)
    content: str = ""
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class HarnessUsage(_Serializable):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0
    cost_usd: float | None = None
    model: str | None = None


@dataclass
class HarnessResult(_Serializable):
    harness: str
    status: str
    output_text: str
    exit_code: int = 0
    session_id: str | None = None
    duration_seconds: float = 0.0
    usage: HarnessUsage | None = None
    events: list[HarnessEvent] = field(default_factory=list)
    artifacts: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "completed" and self.exit_code == 0


HarnessEventCallback = Callable[[HarnessEvent], None]


class HarnessAdapter(ABC):
    name: str
    description: str
    capabilities: HarnessCapabilities
    config: HarnessConfig

    @abstractmethod
    def is_available(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        """Report availability and provide a diagnostic detail."""

    def healthcheck(self, env: Mapping[str, str] | None = None) -> dict[str, Any]:
        available, detail = self.is_available(env)
        credentials = credential_pattern(
            os.environ if env is None else env, self.config.env_overrides
        )
        return redact(
            {
                "name": self.name,
                "description": self.description,
                "available": available,
                "detail": detail,
                "capabilities": self.capabilities.to_dict(),
            },
            credentials,
        )

    @abstractmethod
    def run_task(
        self, task: HarnessTask, *, on_event: HarnessEventCallback | None = None
    ) -> HarnessResult:
        """Execute a task and return the normalized result."""

    async def arun_task(
        self, task: HarnessTask, *, on_event: HarnessEventCallback | None = None
    ) -> HarnessResult:
        return await asyncio.to_thread(self.run_task, task, on_event=on_event)

"""Public API for pluggable research agent harnesses."""

from .builtin import BuiltinHarness
from .claude_code import ClaudeCodeHarness
from .cli_base import CliHarnessAdapter, CliStreamState
from .codex_cli import CodexCliHarness
from .open_harness import OpenHarnessAdapter
from .pi_agent import PiAgentHarness
from .protocol import (
    AUTO_HARNESS,
    DEFAULT_HARNESS,
    HARNESS_ALIASES,
    HARNESS_BINARIES,
    KNOWN_HARNESSES,
    HarnessAdapter,
    HarnessCapabilities,
    HarnessConfig,
    HarnessError,
    HarnessEvent,
    HarnessEventCallback,
    HarnessExecutionError,
    HarnessResult,
    HarnessTask,
    HarnessUnavailableError,
    HarnessUsage,
)
from .registry import (
    DEFAULT_REGISTRY,
    HarnessRegistry,
    create_harness,
    detect_external_harness_binaries,
    get_default_registry,
    list_harnesses,
    normalize_harness_name,
    register_harness,
    resolve_harness_name,
    summarize_harness_config,
)

__all__ = [
    "AUTO_HARNESS",
    "DEFAULT_HARNESS",
    "DEFAULT_REGISTRY",
    "HARNESS_ALIASES",
    "HARNESS_BINARIES",
    "KNOWN_HARNESSES",
    "BuiltinHarness",
    "ClaudeCodeHarness",
    "CliHarnessAdapter",
    "CliStreamState",
    "CodexCliHarness",
    "HarnessAdapter",
    "HarnessCapabilities",
    "HarnessConfig",
    "HarnessError",
    "HarnessEvent",
    "HarnessEventCallback",
    "HarnessExecutionError",
    "HarnessRegistry",
    "HarnessResult",
    "HarnessTask",
    "HarnessUnavailableError",
    "HarnessUsage",
    "OpenHarnessAdapter",
    "PiAgentHarness",
    "create_harness",
    "detect_external_harness_binaries",
    "get_default_registry",
    "list_harnesses",
    "normalize_harness_name",
    "register_harness",
    "resolve_harness_name",
    "summarize_harness_config",
]

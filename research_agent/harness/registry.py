"""Register adapters and resolve the harness to use for a task."""

import os
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from research_agent.diagnostics import credential_pattern, redact

from .builtin import BuiltinHarness
from .claude_code import ClaudeCodeHarness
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
    HarnessConfig,
    HarnessUnavailableError,
)

_AUTO_ORDER = (*HARNESS_BINARIES, DEFAULT_HARNESS)


def _name_key(name: str | None) -> str:
    return (name or "").strip().lower()


def _configured_name(name: str | None, env: Mapping[str, str]) -> str:
    return (
        _name_key(name)
        or _name_key(env.get("AGENT_HARNESS"))
        or _name_key(env.get("HARNESS"))
        or DEFAULT_HARNESS
    )


def _selection_order(name: str) -> tuple[str, ...]:
    return _AUTO_ORDER if name == AUTO_HARNESS else (name,)


def _adapter_config(
    config: HarnessConfig, selection: str, candidate: str
) -> HarnessConfig:
    binary = config.binary
    if binary and selection != candidate:
        # Auto can associate a binary override with a known CLI by its basename.
        basename = Path(binary).name.lower().removesuffix(".exe")
        if selection != AUTO_HARNESS or basename not in HARNESS_BINARIES.get(
            candidate, ()
        ):
            binary = None
    return replace(config, harness=candidate, binary=binary)


def detect_external_harness_binaries(
    env: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    path = None if env is None else env.get("PATH", os.defpath)
    detected = {}
    for name, candidates in HARNESS_BINARIES.items():
        binary = next(
            (
                found
                for candidate in candidates
                if (found := shutil.which(candidate, path=path))
            ),
            None,
        )
        detected[name] = {
            "installed": binary is not None,
            "binary": Path(binary).name if binary else None,
        }
    return detected


class HarnessRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Callable[[HarnessConfig], HarnessAdapter]] = {}
        self._aliases: dict[str, str] = {}

    def _normalize(self, name: str | None) -> str:
        key = _name_key(name) or DEFAULT_HARNESS
        canonical = self._aliases.get(key, HARNESS_ALIASES.get(key, key))
        choices = tuple(
            dict.fromkeys((*KNOWN_HARNESSES, AUTO_HARNESS, *self._factories))
        )
        if canonical not in choices:
            raise ValueError(
                f"Unknown agent harness. Choose from: {', '.join(choices)}."
            )
        return canonical

    def register(
        self,
        name: str,
        factory: Callable[[HarnessConfig], HarnessAdapter],
        *,
        aliases: Iterable[str] = (),
        overwrite: bool = False,
    ) -> None:
        key = _name_key(name)
        canonical = HARNESS_ALIASES.get(key, key)
        if not canonical or canonical == AUTO_HARNESS or canonical in self._aliases:
            raise ValueError(
                "Choose a non-empty harness name that is not reserved or an alias."
            )
        if canonical in self._factories and not overwrite:
            raise ValueError(f"Harness {canonical!r} is already registered.")

        new_aliases = {_name_key(alias) for alias in aliases}
        reserved = {"", AUTO_HARNESS, *KNOWN_HARNESSES, *self._factories} - {canonical}
        for alias in sorted(new_aliases):
            owner = self._aliases.get(alias, HARNESS_ALIASES.get(alias, canonical))
            if alias in reserved or owner != canonical:
                raise ValueError(
                    f"Harness alias {alias!r} is already in use or reserved."
                )

        self._factories[canonical] = factory
        self._remove_aliases(canonical)
        self._aliases.update({alias: canonical for alias in new_aliases - {canonical}})

    def _remove_aliases(self, name: str) -> None:
        self._aliases = {
            alias: owner for alias, owner in self._aliases.items() if owner != name
        }

    def unregister(self, name: str) -> None:
        canonical = self._normalize(name)
        self._factories.pop(canonical, None)
        self._remove_aliases(canonical)

    def list_names(self) -> tuple[str, ...]:
        return tuple(self._factories)

    def list_harnesses(
        self, env: Mapping[str, str] | None = None
    ) -> list[dict[str, Any]]:
        settings = os.environ if env is None else env
        name = _configured_name(None, settings)
        selection = self._aliases.get(name, HARNESS_ALIASES.get(name, name))
        config = HarnessConfig._from_env(settings, selection)
        return [
            factory(_adapter_config(config, selection, name)).healthcheck(env)
            for name, factory in self._factories.items()
        ]

    def create(
        self,
        name: str | None = None,
        *,
        config: HarnessConfig | None = None,
        env: Mapping[str, str] | None = None,
    ) -> HarnessAdapter:
        settings = os.environ if env is None else env
        if not _name_key(name) and config is not None:
            name = config.harness
        selection = self._normalize(_configured_name(name, settings))
        config = (
            config
            if config is not None
            else HarnessConfig._from_env(settings, selection)
        )
        for candidate in _selection_order(selection):
            factory = self._factories.get(candidate)
            if factory is None:
                continue
            adapter = factory(_adapter_config(config, selection, candidate))
            available, detail = adapter.is_available(env)
            if available:
                return adapter
            if selection != AUTO_HARNESS:
                raise HarnessUnavailableError(
                    f"Harness {candidate!r} is unavailable. {detail}"
                )

        registered = ", ".join(self.list_names()) or "none"
        if selection == AUTO_HARNESS:
            raise HarnessUnavailableError(
                f"No harness is available for auto selection. Registered harnesses: {registered}."
            )
        raise HarnessUnavailableError(
            f"No adapter is registered for harness {selection!r}. Registered harnesses: {registered}. "
            "Register an adapter or set AGENT_HARNESS=builtin."
        )


DEFAULT_REGISTRY = HarnessRegistry()
DEFAULT_REGISTRY.register(DEFAULT_HARNESS, BuiltinHarness)
DEFAULT_REGISTRY.register(ClaudeCodeHarness.name, ClaudeCodeHarness)
DEFAULT_REGISTRY.register(CodexCliHarness.name, CodexCliHarness)
DEFAULT_REGISTRY.register(PiAgentHarness.name, PiAgentHarness)
DEFAULT_REGISTRY.register(OpenHarnessAdapter.name, OpenHarnessAdapter)


def get_default_registry() -> HarnessRegistry:
    return DEFAULT_REGISTRY


def normalize_harness_name(name: str | None) -> str:
    return DEFAULT_REGISTRY._normalize(name)


def resolve_harness_name(
    name: str | None = None, env: Mapping[str, str] | None = None
) -> str:
    return normalize_harness_name(
        _configured_name(name, os.environ if env is None else env)
    )


def register_harness(
    name: str,
    factory: Callable[[HarnessConfig], HarnessAdapter],
    *,
    aliases: Iterable[str] = (),
    overwrite: bool = False,
) -> None:
    DEFAULT_REGISTRY.register(name, factory, aliases=aliases, overwrite=overwrite)


def create_harness(
    name: str | None = None,
    *,
    config: HarnessConfig | None = None,
    env: Mapping[str, str] | None = None,
) -> HarnessAdapter:
    return DEFAULT_REGISTRY.create(name, config=config, env=env)


def list_harnesses(env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    return DEFAULT_REGISTRY.list_harnesses(env)


def summarize_harness_config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    config = HarnessConfig.from_env(env)
    registered = DEFAULT_REGISTRY.list_names()
    available = [
        name
        for name, check in zip(registered, list_harnesses(env), strict=True)
        if check["available"]
    ]
    effective = next(
        (name for name in _selection_order(config.harness) if name in available), None
    )
    return redact(
        {
            "configured_harness": config.harness,
            "effective_harness": effective,
            "registered_harnesses": list(registered),
            "available_harnesses": available,
            "detected_binaries": detect_external_harness_binaries(env),
            "model_override": config.model,
            "timeout_seconds": config.timeout_seconds,
            "max_turns": config.max_turns,
        },
        credential_pattern(env),
    )

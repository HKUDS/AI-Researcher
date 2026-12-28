"""Resolve LiteLLM and OpenAI client configuration from the current environment."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, TypedDict
from urllib.parse import quote, urlsplit, urlunsplit

DEFAULT_COMPLETION_MODEL = "gpt-4o-2024-08-06"
DEFAULT_CHEEP_MODEL = "gpt-4o-mini-2024-07-18"
DEFAULT_EMBEDDING_MODEL = "text-embedding-3-small"
_LOCAL_API_KEY = "local-no-key-required"


@dataclass(frozen=True)
class _Preset:
    key_env: str | None = None
    base_env: str | None = None
    default_base: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)


_PRESETS = {
    "openai": _Preset("OPENAI_API_KEY"),
    "anthropic": _Preset("ANTHROPIC_API_KEY"),
    "gemini": _Preset("GEMINI_API_KEY"),
    "deepseek": _Preset("DEEPSEEK_API_KEY", "DEEPSEEK_API_BASE", "https://api.deepseek.com"),
    "openrouter": _Preset("OPENROUTER_API_KEY", "OPENROUTER_API_BASE", "https://openrouter.ai/api/v1"),
    "trustedrouter": _Preset(
        "TRUSTEDROUTER_API_KEY", "TRUSTEDROUTER_API_BASE", "https://api.trustedrouter.com/v1",
        headers={"X-Title": "AI-Researcher"},
    ),
    "ollama": _Preset(base_env="OLLAMA_API_BASE", default_base="http://localhost:11434"),
    "vllm": _Preset(base_env="VLLM_API_BASE", default_base="http://localhost:8000/v1"),
    # Existing OpenAI SDK configurations use this key for compatible servers.
    "openai_compatible": _Preset("OPENAI_API_KEY"),
}
_OPENAI_COMPATIBLE = {"vllm", "openai_compatible"}
_BASE_URL_ENV = ("API_BASE_URL", "OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_BASE_URL")
_PROVIDER_HOSTS = {
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "gemini",
    "api.deepseek.com": "deepseek",
    "openrouter.ai": "openrouter",
    "api.trustedrouter.com": "trustedrouter",
}


@dataclass(frozen=True)
class ProviderConfig:
    provider: str
    api_base: str | None
    api_key: str | None = field(repr=False)


class ProviderSummary(TypedDict):
    provider: str
    completion_model: str
    cheep_model: str
    embedding_model: str
    api_base: str | None
    api_key_configured: bool


def resolve_cheep_model(env: Mapping[str, str] | None = None) -> str:
    """Use the configured completion model when no auxiliary model is set."""
    env = os.environ if env is None else env
    return env.get("CHEEP_MODEL") or env.get("COMPLETION_MODEL") or DEFAULT_CHEEP_MODEL


def _model_prefix(model: str) -> str | None:
    prefix, slash, _ = model.partition("/")
    return prefix if slash and prefix in _PRESETS else None


def _is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return host is not None and ip_address(host).is_loopback
    except ValueError:
        return False


def is_local_provider(provider: str, api_base: str | None) -> bool:
    return provider in {"ollama", "vllm"} or (
        provider == "openai_compatible" and api_base is not None and _is_loopback(urlsplit(api_base).hostname)
    )


def infer_provider(model: str, api_base: str | None = None, provider: str | None = None) -> str:
    """Infer a preset from a LiteLLM prefix, endpoint, or native model name."""
    if provider and provider.strip():
        preset = provider.strip().lower()
        if preset not in _PRESETS:
            raise ValueError("Unsupported LLM provider. Choose one of: " + ", ".join(_PRESETS))
        return preset

    prefix = _model_prefix(model)
    if prefix and prefix != "openai":
        return prefix
    if api_base:
        url = urlsplit(api_base)
        if url.hostname in _PROVIDER_HOSTS:
            return _PROVIDER_HOSTS[url.hostname]
        if _is_loopback(url.hostname) and url.port == 11434 and not url.path.startswith("/v1"):
            return "ollama"
        return "openai_compatible"

    if prefix:
        return prefix
    for stem, preset in (("claude-", "anthropic"), ("gemini-", "gemini"), ("deepseek-", "deepseek")):
        if model.startswith(stem):
            return preset
    return "openai"


def resolve_model_name(model: str, provider: str | None = None, api_base: str | None = None) -> str:
    """Return the model name with any routing prefix required by LiteLLM."""
    prefix = _model_prefix(model)
    if prefix and prefix not in _OPENAI_COMPATIBLE and prefix != "trustedrouter":
        return model
    preset = infer_provider(model, api_base, provider)
    if preset == "trustedrouter":
        # LiteLLM has no TrustedRouter route. Its own models, such as trustedrouter/auto, keep the prefix as vendor.
        _, _, model_id = model.partition("/")
        return f"openai/{model_id if prefix and '/' in model_id else model}"
    if prefix:
        _, _, model = model.partition("/")
    if preset in _OPENAI_COMPATIBLE:
        return f"openai/{model}"
    if preset != "openai":
        return f"{preset}/{model}"
    if api_base and urlsplit(api_base).hostname != "api.openai.com":
        return f"openai/{model}"
    return model


def resolve_provider_config(
    model: str, *, api_base: str | None = None, api_key: str | None = None, provider: str | None = None,
    env: Mapping[str, str] | None = None,
) -> ProviderConfig:
    """Resolve endpoint and credentials for a completion model."""
    env = os.environ if env is None else env
    api_base = api_base or next((value for name in _BASE_URL_ENV if (value := env.get(name))), None)
    configured = (provider or env.get("LLM_PROVIDER") or "").strip().lower() or None
    prefix = _model_prefix(model)
    # An explicit model route can coexist with a different default provider.
    if prefix and prefix != "openai":
        configured = prefix
    elif prefix == "openai" and configured not in _OPENAI_COMPATIBLE:
        configured = None

    provider = infer_provider(model, api_base, configured)
    preset = _PRESETS[provider]
    api_base = api_base or (env.get(preset.base_env) if preset.base_env else None) or preset.default_base
    api_key = api_key or env.get("LLM_API_KEY") or (env.get(preset.key_env) if preset.key_env else None)
    if not api_key and is_local_provider(provider, api_base):
        api_key = _LOCAL_API_KEY
    return ProviderConfig(provider, api_base, api_key or None)


def _require_own_key(config: ProviderConfig) -> None:
    """Stop LiteLLM and the OpenAI SDK from sending OPENAI_API_KEY to TrustedRouter when its key is unset."""
    if config.provider == "trustedrouter" and not config.api_key:
        raise ValueError("Set TRUSTEDROUTER_API_KEY or LLM_API_KEY to use TrustedRouter.")


def build_completion_kwargs(
    model: str,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    provider: str | None = None,
    extra_kwargs: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build LiteLLM completion arguments, dropping unset optional values."""
    kwargs = dict(extra_kwargs or {})
    base_url = kwargs.pop("base_url", None)
    extra_base = kwargs.pop("api_base", None)
    extra_key = kwargs.pop("api_key", None)
    config = resolve_provider_config(
        model, api_base=api_base or base_url or extra_base, api_key=api_key or extra_key, provider=provider
    )
    _require_own_key(config)
    if headers := _PRESETS[config.provider].headers:
        kwargs["extra_headers"] = {**headers, **(kwargs.get("extra_headers") or {})}
    kwargs.update(
        model=resolve_model_name(model, config.provider, config.api_base),
        api_base=config.api_base,
        api_key=config.api_key,
    )
    return {key: value for key, value in kwargs.items() if value is not None}


def resolve_openai_client_kwargs(
    *, api_base: str | None = None, api_key: str | None = None, provider: str | None = None
) -> dict[str, Any]:
    """Build OpenAI SDK arguments for embeddings and compatible endpoints."""
    model = "" if provider or api_base else os.getenv("COMPLETION_MODEL") or DEFAULT_COMPLETION_MODEL
    config = resolve_provider_config(model, api_base=api_base, api_key=api_key, provider=provider)

    # Native chat providers use OpenAI embeddings unless a compatible endpoint is configured.
    # Preserve OpenRouter and TrustedRouter chat setups with separate OpenAI embedding credentials.
    explicit_base = api_base or any(os.getenv(name) for name in _BASE_URL_ENV)
    if config.provider in {"anthropic", "gemini", "deepseek"} or (
        config.provider in {"openrouter", "trustedrouter"}
        and not (provider or explicit_base)
        and (api_key or os.getenv("OPENAI_API_KEY"))
    ):
        return {
            key: value
            for key, value in {"api_key": api_key or os.getenv("OPENAI_API_KEY"), "base_url": api_base}.items()
            if value
        }

    _require_own_key(config)
    base_url = config.api_base
    if config.provider == "ollama" and base_url and not urlsplit(base_url).path.rstrip("/").endswith("/v1"):
        base_url = f"{base_url.rstrip('/')}/v1"
    headers = dict(_PRESETS[config.provider].headers)
    client_kwargs = {"api_key": config.api_key, "base_url": base_url, "default_headers": headers}
    return {key: value for key, value in client_kwargs.items() if value}


def summarize_provider_config(env: Mapping[str, str] | None = None) -> ProviderSummary:
    """Report model and endpoint settings without returning credentials."""
    env = os.environ if env is None else env
    completion_model = env.get("COMPLETION_MODEL") or DEFAULT_COMPLETION_MODEL
    config = resolve_provider_config(completion_model, env=env)
    secrets = {
        value
        for name in ("LLM_API_KEY", *(preset.key_env for preset in _PRESETS.values() if preset.key_env))
        if (value := env.get(name))
    }

    def redact(value: str) -> str:
        for secret in sorted(secrets, key=len, reverse=True):
            value = value.replace(secret, "[redacted]").replace(quote(secret, safe=""), "[redacted]")
        return value

    base_url = None
    if config.api_base:
        url = urlsplit(config.api_base)
        if url.scheme not in {"http", "https"} or not url.hostname:
            raise ValueError("The LLM API base must be an HTTP or HTTPS URL with a hostname.")
        base_url = redact(urlunsplit((url.scheme, url.netloc.rsplit("@", 1)[-1], url.path, "", "")))

    return {
        "provider": config.provider,
        "completion_model": redact(completion_model),
        "cheep_model": redact(resolve_cheep_model(env)),
        "embedding_model": redact(env.get("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL),
        "api_base": base_url,
        "api_key_configured": bool(config.api_key and config.api_key.strip() and config.api_key != _LOCAL_API_KEY),
    }

import asyncio
import json
import logging
import re
import runpy
import tomllib
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_resilience import agent_runtime as agent_runtime
from test_agent_resilience import offline_inno as offline_inno
from test_agent_resilience import stub

from research_agent import cli as research_cli
from research_agent.llm_config import (
    build_completion_kwargs,
    infer_provider,
    resolve_model_name,
    resolve_openai_client_kwargs,
    summarize_provider_config,
)

ROOT = Path(__file__).resolve().parents[1]
LOCAL_KEY = "local-no-key-required"


@pytest.fixture(autouse=True)
def clean_llm_env(monkeypatch):
    for variable in (
        "LLM_PROVIDER", "LLM_API_KEY", "COMPLETION_MODEL", "CHEEP_MODEL", "EMBEDDING_MODEL",
        "API_BASE_URL", "OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_BASE_URL",
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
        "TRUSTEDROUTER_API_KEY", "TRUSTEDROUTER_API_BASE",
        "DEEPSEEK_API_BASE", "OPENROUTER_API_BASE", "OLLAMA_API_BASE", "VLLM_API_BASE",
    ):
        monkeypatch.delenv(variable, raising=False)


@pytest.mark.parametrize(
    ("provider", "model", "routed_model", "key_env", "base_arg", "expected_base"),
    [
        ("openai", "gpt-4o", "gpt-4o", "OPENAI_API_KEY", None, None),
        ("anthropic", "claude-sonnet-4-5", "anthropic/claude-sonnet-4-5", "ANTHROPIC_API_KEY", None, None),
        ("gemini", "gemini-2.5-flash", "gemini/gemini-2.5-flash", "GEMINI_API_KEY", None, None),
        ("deepseek", "deepseek-chat", "deepseek/deepseek-chat", "DEEPSEEK_API_KEY", None, "https://api.deepseek.com"),
        (
            "openrouter", "google/gemini-2.5-flash", "openrouter/google/gemini-2.5-flash",
            "OPENROUTER_API_KEY", None, "https://openrouter.ai/api/v1",
        ),
        ("ollama", "qwen3:8b", "ollama/qwen3:8b", None, None, "http://localhost:11434"),
        ("vllm", "meta-llama/checkpoint", "openai/meta-llama/checkpoint", None, None, "http://localhost:8000/v1"),
        ("openai_compatible", "gpt-oss", "openai/gpt-oss", None, "http://127.0.0.1:8001/v1", "http://127.0.0.1:8001/v1"),
    ],
)
def test_completion_presets(monkeypatch, provider, model, routed_model, key_env, base_arg, expected_base):
    monkeypatch.setenv("LLM_PROVIDER", provider.upper())
    if key_env:
        monkeypatch.setenv(key_env, "provider-test-key")
    extras = {"stream": False, "temperature": 0, "tools": None}
    expected = {"model": routed_model, "api_key": "provider-test-key" if key_env else LOCAL_KEY}
    if expected_base:
        expected["api_base"] = expected_base
    assert build_completion_kwargs(model, api_base=base_arg, extra_kwargs=extras) == {
        **expected, "stream": False, "temperature": 0,
    }
    assert extras == {"stream": False, "temperature": 0, "tools": None}


@pytest.mark.parametrize(
    ("model", "base", "expected", "routed"),
    [
        ("openrouter/google/gemini", None, "openrouter", "openrouter/google/gemini"),
        ("trustedrouter/google/gemini", None, "trustedrouter", "openai/google/gemini"),
        ("trustedrouter/openai/gpt-oss-120b", None, "trustedrouter", "openai/openai/gpt-oss-120b"),
        ("trustedrouter/auto", None, "trustedrouter", "openai/trustedrouter/auto"),
        ("anthropic/claude", None, "anthropic", "anthropic/claude"),
        ("gemini/gemini", None, "gemini", "gemini/gemini"),
        ("deepseek/deepseek-reasoner", None, "deepseek", "deepseek/deepseek-reasoner"),
        ("ollama/qwen3", None, "ollama", "ollama/qwen3"),
        ("openai/gpt-4o", None, "openai", "openai/gpt-4o"),
        ("vllm/openai/gpt-oss-20b", None, "vllm", "openai/openai/gpt-oss-20b"),
        ("openai_compatible/model", None, "openai_compatible", "openai/model"),
        ("claude-example", None, "anthropic", "anthropic/claude-example"),
        ("gpt-oss", "http://localhost:8000/v1", "openai_compatible", "openai/gpt-oss"),
        ("gpt-oss", "https://gateway.example/v1", "openai_compatible", "openai/gpt-oss"),
        ("qwen3", "http://127.0.0.1:11434", "ollama", "ollama/qwen3"),
        ("google/gemini", "https://openrouter.ai/api/v1", "openrouter", "openrouter/google/gemini"),
        ("google/gemini", "https://api.trustedrouter.com/v1", "trustedrouter", "openai/google/gemini"),
        ("gpt-4o", "https://api.openai.com/v1", "openai", "gpt-4o"),
    ],
)
def test_inference_and_litellm_model_names(model, base, expected, routed):
    assert infer_provider(model, base) == expected
    assert resolve_model_name(model, api_base=base) == routed


def test_explicit_provider_and_model_prefix_override_default(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test-key")
    assert build_completion_kwargs("model", provider="vllm")["model"] == "openai/model"
    assert build_completion_kwargs("anthropic/claude-example") == {
        "model": "anthropic/claude-example",
        "api_key": "anthropic-test-key",
    }
    with pytest.raises(ValueError, match="Unsupported LLM provider"):
        infer_provider("model", provider="unknown")


@pytest.mark.parametrize(
    ("provider", "provider_base"),
    [
        ("openrouter", "OPENROUTER_API_BASE"),
        ("trustedrouter", "TRUSTEDROUTER_API_BASE"),
        ("ollama", "OLLAMA_API_BASE"),
        ("vllm", "VLLM_API_BASE"),
        ("deepseek", "DEEPSEEK_API_BASE"),
    ],
)
def test_api_base_precedence(monkeypatch, provider, provider_base):
    monkeypatch.setenv("LLM_API_KEY", "generic-key")
    levels = [
        ("API_BASE_URL", "https://generic.example/v1"),
        ("OPENAI_API_BASE", "https://openai-api-base.example/v1"),
        ("OPENAI_BASE_URL", "https://openai-base-url.example/v1"),
        (provider_base, "https://provider.example/v1"),
    ]
    for name, url in levels:
        monkeypatch.setenv(name, url)
    assert build_completion_kwargs("model", provider=provider, api_base="https://explicit.example/v1")[
        "api_base"
    ] == "https://explicit.example/v1"
    for name, url in levels:
        assert build_completion_kwargs("model", provider=provider)["api_base"] == url
        monkeypatch.delenv(name)


def test_key_precedence_and_legacy_openai_endpoint(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "legacy-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example/v1")
    assert build_completion_kwargs("model") == {
        "model": "openai/model", "api_base": "https://gateway.example/v1", "api_key": "legacy-key",
    }
    monkeypatch.setenv("LLM_API_KEY", "generic-key")
    assert build_completion_kwargs("model")["api_key"] == "generic-key"
    assert build_completion_kwargs("model", api_key="explicit-key")["api_key"] == "explicit-key"


def test_extra_kwargs_are_merged_and_explicit_connection_arguments_win():
    kwargs = build_completion_kwargs(
        "model",
        api_base="http://localhost:8000/v1",
        api_key="explicit-key",
        extra_kwargs={"model": "wrong-model", "base_url": "https://ignored.example", "api_key": "ignored-key"},
    )
    assert kwargs == {"model": "openai/model", "api_base": "http://localhost:8000/v1", "api_key": "explicit-key"}
    assert build_completion_kwargs("anthropic/claude-example", extra_kwargs={"base_url": None}) == {
        "model": "anthropic/claude-example",
    }


@pytest.mark.parametrize(
    ("provider", "api_base", "expected_base"),
    [
        (None, "http://127.0.0.1:8000/v1", "http://127.0.0.1:8000/v1"),
        ("openai_compatible", "http://[::1]:8000/v1", "http://[::1]:8000/v1"),
        ("vllm", None, "http://localhost:8000/v1"),
        ("ollama", None, "http://localhost:11434/v1"),
    ],
)
def test_openai_client_kwargs_for_local_endpoints(provider, api_base, expected_base):
    assert resolve_openai_client_kwargs(provider=provider, api_base=api_base) == {
        "base_url": expected_base, "api_key": LOCAL_KEY,
    }


def test_remote_compatible_endpoint_has_no_placeholder():
    assert resolve_openai_client_kwargs(api_base="https://localhost.example/v1") == {
        "base_url": "https://localhost.example/v1",
    }
    assert build_completion_kwargs("model", api_base="https://127.0.0.1.example/v1") == {
        "model": "openai/model", "api_base": "https://127.0.0.1.example/v1",
    }
    assert resolve_openai_client_kwargs() == {}


def test_openrouter_chat_preserves_separate_openai_embeddings(monkeypatch):
    monkeypatch.setenv("COMPLETION_MODEL", "openrouter/provider/model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-key")
    monkeypatch.setenv("OPENAI_API_KEY", "embedding-key")
    assert build_completion_kwargs("openrouter/provider/model")["api_key"] == "router-key"
    assert resolve_openai_client_kwargs() == {"api_key": "embedding-key"}


def test_trustedrouter_uses_its_own_key_and_names_the_app(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    with pytest.raises(ValueError, match="TRUSTEDROUTER_API_KEY"):
        build_completion_kwargs("trustedrouter/provider/model")
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "trusted-key")
    expected = {
        "model": "openai/provider/model",
        "api_key": "trusted-key",
        "api_base": "https://api.trustedrouter.com/v1",
        "extra_headers": {"X-Title": "AI-Researcher"},
    }
    assert build_completion_kwargs("trustedrouter/provider/model") == expected
    assert build_completion_kwargs("provider/model", provider="trustedrouter") == expected
    for other in ("openrouter/provider/model", "gpt-4o"):
        assert "extra_headers" not in build_completion_kwargs(other)


def test_trustedrouter_embeddings(monkeypatch):
    monkeypatch.setenv("COMPLETION_MODEL", "trustedrouter/provider/model")
    monkeypatch.setenv("TRUSTEDROUTER_API_KEY", "trusted-key")
    assert resolve_openai_client_kwargs() == {
        "api_key": "trusted-key",
        "base_url": "https://api.trustedrouter.com/v1",
        "default_headers": {"X-Title": "AI-Researcher"},
    }
    monkeypatch.setenv("OPENAI_API_KEY", "embedding-key")
    assert resolve_openai_client_kwargs() == {"api_key": "embedding-key"}
    monkeypatch.delenv("TRUSTEDROUTER_API_KEY")
    with pytest.raises(ValueError, match="TRUSTEDROUTER_API_KEY"):
        resolve_openai_client_kwargs(provider="trustedrouter")


def test_summary_redacts_credentials_and_reports_models(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("COMPLETION_MODEL", "primary-test-model")
    monkeypatch.setenv("CHEEP_MODEL", "aux-test-model")
    monkeypatch.setenv("EMBEDDING_MODEL", "embedding-test-model")
    monkeypatch.setenv("LLM_API_KEY", "secret-test-key")
    monkeypatch.setenv("API_BASE_URL", "https://user:password@gateway.example/secret-test-key/v1?token=query-secret#fragment")
    summary = summarize_provider_config()
    assert summary == {
        "provider": "openai_compatible",
        "completion_model": "primary-test-model",
        "cheep_model": "aux-test-model",
        "embedding_model": "embedding-test-model",
        "api_base": "https://gateway.example/[redacted]/v1",
        "api_key_configured": True,
    }
    encoded = json.dumps(summary)
    for secret in ("user", "password", "secret-test-key", "query-secret", "fragment"):
        assert secret not in encoded

    monkeypatch.delenv("LLM_API_KEY")
    monkeypatch.delenv("CHEEP_MODEL")
    monkeypatch.setenv("API_BASE_URL", "http://localhost:8000/v1")
    local = summarize_provider_config()
    assert local["api_key_configured"] is False
    assert local["cheep_model"] == "primary-test-model"


def test_constants_export_resolved_legacy_openrouter_config(monkeypatch):
    monkeypatch.setenv("COMPLETION_MODEL", "openrouter/provider/model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "router-key")
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.ai/api/v1")
    monkeypatch.setattr("dotenv.load_dotenv", lambda: False)
    constants = runpy.run_path(str(ROOT / "research_agent/constant.py"))
    assert constants["LLM_PROVIDER"] == "openrouter"
    assert constants["LLM_API_KEY"] == "router-key"
    assert constants["API_BASE_URL"] == "https://openrouter.ai/api/v1"


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
def test_core_passes_provider_kwargs_to_litellm(agent_runtime, monkeypatch, async_mode):
    monkeypatch.setenv("API_BASE_URL", "http://127.0.0.1:8000/v1")
    runtime = agent_runtime.MetaChain()
    agent = SimpleNamespace(model="gpt-oss", instructions="System", examples=[], functions=[], tool_choice=None)
    history = [{"role": "user", "content": "Prompt"}]
    response = {"choices": [{"message": {"role": "assistant", "content": "Offline response"}}]}
    params = {
        "model": "openai/gpt-oss",
        "api_key": LOCAL_KEY,
        "api_base": "http://127.0.0.1:8000/v1",
        "messages": [{"role": "system", "content": "System"}, *history],
        "stream": False,
    }
    if async_mode:
        agent_runtime.acompletion.return_value = response
        assert asyncio.run(runtime.get_chat_completion_async(agent, history, {}, None, False, False)) == response
        agent_runtime.acompletion.assert_awaited_once_with(**params)
    else:
        agent_runtime.completion.return_value = response
        assert runtime.get_chat_completion(agent, history, {}, None, False, False) == response
        agent_runtime.completion.assert_called_once_with(**params)


def test_core_preserves_deepseek_model_in_prompt_tool_mode(agent_runtime, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    agent_runtime.acompletion.return_value = {"choices": [{"message": {"content": "Answer"}}]}
    agent = SimpleNamespace(model="deepseek-reasoner", instructions="", examples=[], functions=[], tool_choice="required")
    history = [{"role": "user", "content": "Prompt"}]
    runtime = agent_runtime.MetaChain()
    asyncio.run(runtime.get_chat_completion_async(agent, history, {}, None, False, False))
    params = agent_runtime.acompletion.call_args.kwargs
    assert params["model"] == "deepseek/deepseek-reasoner"
    assert params["api_key"] == "deepseek-test-key"
    assert "tool_choice" not in params


def test_rag_uses_local_openai_client_and_embedding_model(monkeypatch, tmp_path):
    monkeypatch.setenv("LLM_PROVIDER", "vllm")
    monkeypatch.setenv("VLLM_API_BASE", "http://localhost:8080/v1")
    monkeypatch.setenv("EMBEDDING_MODEL", "test-embedding-model")
    stub(monkeypatch, "chromadb", logger=Mock(), logging=logging, PersistentClient=Mock())
    stub(monkeypatch, "chromadb.utils", embedding_functions=Mock())
    stub(monkeypatch, "chromadb.api.types", QueryResult=dict)
    openai = stub(monkeypatch, "openai", OpenAI=Mock())
    openai.OpenAI.return_value.embeddings.create.return_value = SimpleNamespace(
        data=[SimpleNamespace(embedding=[0.25, 0.75])]
    )

    memory = runpy.run_path(str(ROOT / "research_agent/inno/memory/rag_memory.py"))
    instance = memory["Memory"](project_path=str(tmp_path))

    openai.OpenAI.assert_called_once_with(api_key=LOCAL_KEY, base_url="http://localhost:8080/v1")
    assert instance.embedder(["query"]) == [[0.25, 0.75]]
    openai.OpenAI.return_value.embeddings.create.assert_called_once_with(
        input=["query"], model="test-embedding-model"
    )


def test_web_settings_show_provider_and_model_fields(monkeypatch):
    stub(monkeypatch, "gradio")
    web = runpy.run_path(str(ROOT / "web_ai_researcher.py"))
    for key in ("LLM_PROVIDER", "COMPLETION_MODEL", "CHEEP_MODEL", "EMBEDDING_MODEL", "API_BASE_URL", "LLM_API_KEY"):
        assert web["is_api_related"](key)
        assert key in web["DEFAULT_ENV_TEMPLATE"]
    assert web["is_api_related"]("TRUSTEDROUTER_API_KEY")
    assert web["get_api_guide"]("TRUSTEDROUTER_API_KEY").startswith("https://trustedrouter.com/console/api-keys")


def test_release_version_is_consistent(monkeypatch):
    config = ConfigParser()
    config.read(ROOT / "setup.cfg", encoding="utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    release = re.search(r"^## \[(\d+\.\d+\.\d+)\]", changelog, re.MULTILINE)
    assert release is not None

    monkeypatch.setattr(
        research_cli.metadata,
        "version",
        Mock(side_effect=research_cli.metadata.PackageNotFoundError),
    )
    assert (
        project["version"]
        == config["metadata"]["version"]
        == research_cli.package_version()
        == release.group(1)
        == "0.3.0"
    )


def test_package_metadata_keeps_core_dependencies_separate():
    config = ConfigParser()
    config.read(ROOT / "setup.cfg", encoding="utf-8")
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    metadata = config["metadata"]
    assert project["name"] == metadata["name"] == "ai-researcher"
    assert project["requires-python"] == config["options"]["python_requires"] == ">=3.11"
    assert metadata["license"] == "MIT"
    assert "LICENSE" in project["license-files"]
    assert {"license", "dependencies", "optional-dependencies"} <= set(project["dynamic"])

    core = set(config["options"]["install_requires"].split())
    assert {"litellm>=1.55.0", "openai>=1.52.0", "python-dotenv>=1.0.0", "pathvalidate>=3.2.1"} <= core
    expected = {
        "browser": {"playwright>=1.48.0", "browsergym>=0.13.0", "gymnasium"},
        "media": {"moviepy", "faster-whisper", "pydub", "SpeechRecognition", "youtube-transcript-api",
                  "Pillow", "python-pptx", "mammoth", "matplotlib"},
        "webui": {"gradio>=4.44.0,<6", "Flask", "uvicorn"},
        "rag": {"chromadb", "sentence-transformers", "docling", "pdfminer.six", "tree-sitter>=0.23.0"},
        "dev": {"pytest>=8.0.0", "ruff>=0.8.0", "pre-commit"},
        "all": {"ai-researcher[browser,media,webui,rag]"},
    }
    extras = {name: set(value.split()) for name, value in config["options.extras_require"].items()}
    assert extras == expected
    optional_names = {requirement.split(">=")[0].lower() for group in extras.values() for requirement in group}
    assert optional_names.isdisjoint(requirement.split(">=")[0].lower() for requirement in core)
    assert not any("==" in requirement for requirement in core.union(*extras.values()))

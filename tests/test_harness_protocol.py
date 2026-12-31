import asyncio
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import quote

import pytest

from research_agent import cli as research_cli
from research_agent.harness import (
    AUTO_HARNESS,
    DEFAULT_HARNESS,
    HARNESS_ALIASES,
    KNOWN_HARNESSES,
    BuiltinHarness,
    HarnessCapabilities,
    HarnessConfig,
    HarnessError,
    HarnessEvent,
    HarnessExecutionError,
    HarnessRegistry,
    HarnessResult,
    HarnessTask,
    HarnessUnavailableError,
    HarnessUsage,
    create_harness,
    detect_external_harness_binaries,
    get_default_registry,
    list_harnesses,
    normalize_harness_name,
    register_harness,
    resolve_harness_name,
    summarize_harness_config,
)
from research_agent.harness import registry as harness_registry
from research_agent.inno.environment import local_sandbox
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    use_tracker,
)
from research_agent.workflow_config import DETAILED_IDEA_MODE, resolve_research_harness


@pytest.mark.parametrize(
    ("name", "canonical"),
    [
        *((name, name) for name in (*KNOWN_HARNESSES, AUTO_HARNESS)),
        *HARNESS_ALIASES.items(),
    ],
)
def test_normalize_harness_names(name, canonical):
    assert normalize_harness_name(f"  {name.upper()}  ") == canonical


def test_resolve_harness_precedence_and_invalid_names():
    env = {"AGENT_HARNESS": "claude", "HARNESS": "codex-cli"}
    assert resolve_harness_name("pi-agent", env) == "pi"
    assert resolve_harness_name(env=env) == "claude-code"
    assert resolve_harness_name(env={**env, "AGENT_HARNESS": " "}) == "codex"
    assert (
        resolve_harness_name(env={}) == normalize_harness_name(None) == DEFAULT_HARNESS
    )
    with pytest.raises(ValueError, match="Choose from.*builtin.*claude-code.*auto"):
        resolve_harness_name(env={**env, "AGENT_HARNESS": "unknown"})


def test_config_from_env_and_serialization():
    assert HarnessConfig.from_env({}) == HarnessConfig()
    config = HarnessConfig.from_env(
        {
            "HARNESS": "open-harness",
            "HARNESS_MODEL": "example/model",
            "LLM_PROVIDER": "openai",
            "HARNESS_BIN": "custom-command",
            "HARNESS_ARGS": '--flag "two words" --format json',
            "HARNESS_TIMEOUT": "1.25",
            "HARNESS_MAX_TURNS": "3",
        }
    )
    assert config == HarnessConfig(
        harness="openharness",
        model="example/model",
        provider="openai",
        binary="custom-command",
        extra_args=("--flag", "two words", "--format", "json"),
        timeout_seconds=1.25,
        max_turns=3,
    )
    config.workplace = Path("workplace")
    config.skill_paths = (Path("skills") / "SKILL.md",)
    config.mcp_servers = {"fixture": {"args": (Path("script.py"),)}}
    config.env_overrides = {"FIXTURE_TOKEN": "config-repr-canary"}
    assert "env_overrides" not in repr(config)
    assert "config-repr-canary" not in repr(config)
    payload = json.loads(json.dumps(config.to_dict(), allow_nan=False))
    assert payload["workplace"] == str(config.workplace)
    assert payload["skill_paths"] == list(map(str, config.skill_paths))
    assert payload["extra_args"] == list(config.extra_args)
    assert payload["mcp_servers"] == {"fixture": {"args": ["script.py"]}}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        *(
            ("HARNESS_TIMEOUT", value)
            for value in ("bad", "0", "-1", "nan", "inf", "1e999")
        ),
        *(("HARNESS_MAX_TURNS", value) for value in ("bad", "0", "-2", "1.5")),
        ("HARNESS_ARGS", '"unterminated'),
    ],
)
def test_config_rejects_invalid_settings(key, value):
    with pytest.raises(ValueError, match=key):
        HarnessConfig.from_env({key: value})


def test_tasks_events_results_and_errors():
    task = HarnessTask(
        "Compare baselines",
        working_dir=Path("workplace"),
        context={"inputs": (Path("data"),)},
        expected_artifacts=("report.md",),
        timeout_seconds=2,
        resume_session_id="old-session",
    )
    assert task.to_dict() == {
        "prompt": "Compare baselines",
        "stage": "research",
        "system_prompt": None,
        "working_dir": "workplace",
        "context": {"inputs": ["data"]},
        "expected_artifacts": ["report.md"],
        "timeout_seconds": 2,
        "resume_session_id": "old-session",
    }
    event = HarnessEvent("text", "builtin", content="Findings", data={"lines": (1, 2)})
    assert datetime.fromisoformat(event.timestamp).tzinfo == UTC
    assert event.to_dict() == {
        "kind": "text",
        "harness": "builtin",
        "timestamp": event.timestamp,
        "content": "Findings",
        "data": {"lines": [1, 2]},
    }
    usage = HarnessUsage(10, 2, 12, 3, 0.002, "fixture")
    assert usage.to_dict() == {
        "prompt_tokens": 10,
        "completion_tokens": 2,
        "total_tokens": 12,
        "cached_prompt_tokens": 3,
        "cost_usd": 0.002,
        "model": "fixture",
    }
    result = HarnessResult(
        "builtin",
        "completed",
        "Findings",
        session_id="session-1",
        duration_seconds=0.5,
        usage=usage,
        events=[event],
        artifacts=["report.md"],
        metadata={"cached": False},
    )
    assert result.ok
    assert not replace(result, status="failed").ok
    assert not replace(result, exit_code=1).ok
    assert json.loads(json.dumps(result.to_dict(), allow_nan=False)) == {
        "harness": "builtin",
        "status": "completed",
        "output_text": "Findings",
        "exit_code": 0,
        "session_id": "session-1",
        "duration_seconds": 0.5,
        "usage": usage.to_dict(),
        "events": [event.to_dict()],
        "artifacts": ["report.md"],
        "metadata": {"cached": False},
    }
    error = HarnessExecutionError(
        "Adapter stopped",
        harness_name="builtin",
        exit_code=2,
        partial_output="Findings",
    )
    assert isinstance(error, HarnessError)
    assert (str(error), error.harness_name, error.exit_code, error.partial_output) == (
        "Adapter stopped",
        "builtin",
        2,
        "Findings",
    )


class StubHarness(BuiltinHarness):
    def __init__(self, config, *, available=True):
        super().__init__(config)
        self.name = config.harness
        self.available = available

    def is_available(self, env=None):
        return self.available, "ready" if self.available else "missing runtime"


def test_registry_registration_aliases_and_duplicate_protection():
    registry = HarnessRegistry()
    registry.register(" CUSTOM ", StubHarness, aliases=(" Partner ",))
    assert registry.list_names() == ("custom",)
    assert registry.create(
        env={"AGENT_HARNESS": "partner", "HARNESS_MODEL": "fixture"}
    ).config == HarnessConfig(harness="custom", model="fixture")
    assert registry.list_harnesses({})[0]["name"] == "custom"
    with pytest.raises(ValueError, match="already registered"):
        registry.register("custom", StubHarness)
    with pytest.raises(ValueError, match="alias"):
        registry.register("other", StubHarness, aliases=("partner",))
    with pytest.raises(ValueError, match="alias"):
        registry.register("other", StubHarness, aliases=("claude",))
    with pytest.raises(ValueError, match="reserved"):
        registry.register("auto", StubHarness)
    registry.register("custom", StubHarness, aliases=("updated",), overwrite=True)
    with pytest.raises(ValueError, match="Unknown"):
        registry.create("partner", env={})
    registry.unregister("updated")
    assert registry.list_names() == ()
    with pytest.raises(ValueError, match="Unknown"):
        registry.create("custom", env={})


def test_default_registry_wrappers_accept_custom_names():
    register_harness("fixture-adapter", StubHarness, aliases=("fixture-alias",))
    try:
        assert normalize_harness_name("fixture-alias") == "fixture-adapter"
        assert (
            create_harness(config=HarnessConfig(harness="fixture-alias"), env={}).name
            == "fixture-adapter"
        )
        assert "fixture-adapter" in [adapter["name"] for adapter in list_harnesses({})]
        assert resolve_research_harness("fixture-alias", env={}) == "fixture-adapter"
    finally:
        get_default_registry().unregister("fixture-adapter")


def test_registry_auto_priority_and_fallback():
    registry = HarnessRegistry()
    registry.register("builtin", BuiltinHarness)
    registry.register("pi", StubHarness)
    registry.register("codex", StubHarness)
    registry.register(
        "claude-code", lambda config: StubHarness(config, available=False)
    )
    assert registry.create("auto", env={}).name == "codex"
    registry.register("claude-code", StubHarness, overwrite=True)
    adapter = registry.create(env={"HARNESS": "auto"})
    assert adapter.name == adapter.config.harness == "claude-code"
    assert registry.create(
        "pi", config=HarnessConfig(model="fixture"), env={"AGENT_HARNESS": "bad"}
    ).config == HarnessConfig(harness="pi", model="fixture")
    for name in ("claude-code", "codex", "pi"):
        registry.unregister(name)
    assert registry.create("auto", env={}).name == "builtin"


def test_registry_explicit_missing_or_unavailable_adapter():
    registry = HarnessRegistry()
    registry.register("builtin", BuiltinHarness)
    registry.register("codex", lambda config: StubHarness(config, available=False))
    with pytest.raises(
        HarnessUnavailableError,
        match="No adapter.*claude-code.*Registered harnesses: builtin, codex",
    ):
        registry.create("claude", env={})
    with pytest.raises(HarnessUnavailableError, match="codex.*missing runtime"):
        registry.create("codex", env={})
    registry.unregister("builtin")
    with pytest.raises(HarnessUnavailableError, match="No harness is available"):
        registry.create("auto", env={})


def test_builtin_healthcheck_is_secret_safe():
    harness = BuiltinHarness(
        HarnessConfig(env_overrides={"FIXTURE_TOKEN": "healthcheck-canary"})
    )
    assert harness.is_available({}) == (True, "Built-in research runtime ready")
    assert harness.healthcheck({}) == {
        "name": "builtin",
        "description": "Built-in MetaChain / LiteLLM research runtime",
        "available": True,
        "detail": "Built-in research runtime ready",
        "capabilities": HarnessCapabilities(
            supports_skills=True,
            supports_token_usage=True,
            supports_docker=True,
        ).to_dict(),
    }


def completion_response():
    return {
        "model": "gpt-4o",
        "choices": [{"message": {"content": "Evidence collected"}}],
        "usage": {
            "prompt_tokens": 8,
            "completion_tokens": 3,
            "total_tokens": 11,
            "prompt_tokens_details": {"cached_tokens": 2},
            "cost": 0.002,
        },
    }


def test_builtin_runner_receives_skills_and_emits_ordered_events(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "litellm", None)
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("  Check sources.\n", encoding="utf-8")
    extra = tmp_path / "notes.markdown"
    extra.write_text("Cite the benchmark.", encoding="utf-8")
    unreadable = tmp_path / "invalid.md"
    unreadable.write_bytes(b"\xff")
    config = HarnessConfig(
        skill_paths=(skill_dir, tmp_path / "missing.md", unreadable, extra)
    )
    task = HarnessTask("Study", system_prompt="Follow the protocol.")
    runner = Mock(return_value=completion_response())
    harness = BuiltinHarness(config, runner=runner)
    seen = []
    result = harness.run_task(task, on_event=seen.append)
    runner.assert_called_once_with(
        replace(
            task,
            system_prompt="Follow the protocol.\n\nCheck sources.\n\nCite the benchmark.",
        ),
        config,
    )
    assert task.system_prompt == "Follow the protocol."
    assert BuiltinHarness().compose_system_prompt(HarnessTask("Study")) is None
    assert result.ok and result.output_text == "Evidence collected"
    assert result.duration_seconds >= 0
    assert result.usage == HarnessUsage(8, 3, 11, 2, model="gpt-4o")
    assert [event.kind for event in seen] == ["start", "text", "usage", "complete"]
    assert result.events == seen
    assert seen[1].content == result.output_text
    assert seen[2].data == result.usage.to_dict()


def test_builtin_failure_and_budget_error_events():
    events = []
    harness = BuiltinHarness(runner=Mock(side_effect=RuntimeError("fixture failure")))
    result = harness.run_task(HarnessTask("Study"), on_event=events.append)
    assert result.status == "failed" and result.exit_code == 1 and not result.ok
    assert [event.kind for event in events] == ["start", "error"]
    assert events[-1].content == "fixture failure"
    error = BudgetExceededError("tokens", 10, 11, {})
    events.clear()
    harness = BuiltinHarness(runner=Mock(side_effect=error))
    with pytest.raises(BudgetExceededError) as caught:
        harness.run_task(HarnessTask("Study"), on_event=events.append)
    assert caught.value is error
    assert [event.kind for event in events] == ["start", "error"]


def test_builtin_async_runner():
    events = []
    runner = Mock(return_value="done")
    with closing(asyncio.new_event_loop()) as loop, ThreadPoolExecutor() as executor:
        loop.set_default_executor(executor)
        result = loop.run_until_complete(
            asyncio.wait_for(
                BuiltinHarness(runner=runner).arun_task(
                    HarnessTask("Study"), on_event=events.append
                ),
                timeout=5,
            )
        )
    assert result.ok and result.output_text == "done"
    assert [event.kind for event in events] == ["start", "text", "complete"]
    runner.assert_called_once()


def test_builtin_default_completion_records_usage_and_checks_budget(monkeypatch):
    complete = Mock(return_value=completion_response())
    monkeypatch.setitem(sys.modules, "litellm", SimpleNamespace(completion=complete))
    monkeypatch.setattr(os, "environ", {"LLM_API_KEY": "fixture-credential"})
    tracker = TokenBudgetTracker.from_env(
        {"MAX_TOKENS_BUDGET": "12", "TOKEN_USAGE_LOG": "false"}
    )
    harness = BuiltinHarness(
        HarnessConfig(model="gpt-4o", provider="openai", timeout_seconds=9)
    )
    task = HarnessTask("Study", system_prompt="Check sources", timeout_seconds=4)
    with use_tracker(tracker):
        result = harness.run_task(task)
        assert result.usage == HarnessUsage(8, 3, 11, 2, 0.002, "gpt-4o")
        assert tracker.records[0].source == "builtin"
        assert tracker.total_tokens == 11
        complete.assert_called_once_with(
            model="gpt-4o",
            api_key="fixture-credential",
            timeout=4,
            messages=[
                {"role": "system", "content": "Check sources"},
                {"role": "user", "content": "Study"},
            ],
        )
        events = []
        with pytest.raises(BudgetExceededError):
            harness.run_task(task, on_event=events.append)
        assert [event.kind for event in events] == ["start", "error"]
        assert tracker.total_tokens == 22
        with pytest.raises(BudgetExceededError):
            harness.run_task(task)
        assert complete.call_count == 2


def test_binary_detection_uses_supplied_path_and_returns_basenames(monkeypatch):
    paths = {
        "claude": "/somewhere/tools/claude",
        "pi-coding-agent": "/elsewhere/pi-coding-agent",
    }
    which = Mock(side_effect=lambda name, *, path: paths.get(name))
    monkeypatch.setattr(harness_registry.shutil, "which", which)
    assert detect_external_harness_binaries({"PATH": "fixture-path"}) == {
        "claude-code": {"installed": True, "binary": "claude"},
        "codex": {"installed": False, "binary": None},
        "pi": {"installed": True, "binary": "pi-coding-agent"},
        "openharness": {"installed": False, "binary": None},
    }
    assert [call.args[0] for call in which.call_args_list] == [
        "claude",
        "codex",
        "pi",
        "pi-coding-agent",
        "openharness",
    ]
    assert all(call.kwargs == {"path": "fixture-path"} for call in which.call_args_list)


def test_summary_redacts_environment_and_distinguishes_binaries_from_adapters(
    monkeypatch,
):
    secret = "diagnostic canary/with symbols"
    monkeypatch.setattr(
        harness_registry.shutil,
        "which",
        lambda name, *, path: "/fixture/bin/codex" if name == "codex" else None,
    )
    summary = summarize_harness_config(
        {
            "AGENT_HARNESS": "auto",
            "HARNESS_ARGS": f'--fixture "{secret}"',
            "HARNESS_BIN": secret,
            "OPENAI_API_KEY": secret,
            "HARNESS_MODEL": quote(secret, safe=""),
            "HARNESS_TIMEOUT": "4.5",
            "HARNESS_MAX_TURNS": "3",
        }
    )
    assert summary == {
        "configured_harness": "auto",
        "effective_harness": "codex",
        "registered_harnesses": ["builtin", "claude-code", "codex", "pi", "openharness"],
        "available_harnesses": ["builtin", "codex"],
        "detected_binaries": detect_external_harness_binaries({}),
        "model_override": "[redacted]",
        "timeout_seconds": 4.5,
        "max_turns": 3,
    }
    assert summary["detected_binaries"]["codex"]["installed"]
    assert secret not in json.dumps(summary)
    assert quote(secret, safe="") not in json.dumps(summary)


@pytest.fixture
def cli_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(
        os,
        "environ",
        {
            "LLM_PROVIDER": "openai",
            "OPENAI_API_KEY": "cli-secret-canary",
            "EXECUTION_MODE": "local",
        },
    )
    monkeypatch.setattr(research_cli, "PROJECT_ROOT", tmp_path)
    instance = tmp_path / "benchmark" / "final" / "vq" / "one_layer_vq.json"
    instance.parent.mkdir(parents=True)
    instance.write_text('{"task1": {}, "source_papers": ["fixture"]}', encoding="utf-8")
    monkeypatch.setattr(research_cli, "_installed", lambda name: False)
    monkeypatch.setattr(research_cli.shutil, "which", lambda name, *, path=None: None)
    monkeypatch.setattr(
        local_sandbox,
        "is_docker_available",
        Mock(side_effect=AssertionError("Docker probe")),
    )


@pytest.mark.parametrize(
    "key", ["AGENT_HARNESS", "HARNESS_TIMEOUT", "HARNESS_MAX_TURNS"]
)
def test_cli_doctor_reports_invalid_harness_settings(
    cli_environment, monkeypatch, capsys, key
):
    monkeypatch.setenv(key, os.environ["OPENAI_API_KEY"])
    assert research_cli.cli(["doctor", "--json", "--strict"]) == 1
    captured = capsys.readouterr()
    assert "cli-secret-canary" not in captured.out + captured.err
    assert json.loads(captured.out)["harness"]["status"] == "error"


def test_cli_doctor_and_harness_list(cli_environment, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_MODEL", os.environ["OPENAI_API_KEY"])
    assert research_cli.cli(["doctor", "--json", "--strict"]) == 0
    report = json.loads(capsys.readouterr().out)["harness"]
    assert report["status"] == "ok" and report["effective_harness"] == "builtin"
    assert report["model_override"] == "[redacted]"
    assert research_cli.cli(["harness", "list", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [adapter["name"] for adapter in report["registered_harnesses"]] == [
        "builtin", "claude-code", "codex", "pi", "openharness"
    ]
    assert report["registered_harnesses"][0] == BuiltinHarness().healthcheck({})
    assert report["detected_binaries"]["codex"] == {"installed": False, "binary": None}


def test_cli_run_harness_override_and_environment_restoration(
    cli_environment, monkeypatch, capsys
):
    monkeypatch.setenv("AGENT_HARNESS", "codex")
    launch = Mock(
        side_effect=lambda *args, **kwargs: (
            os.environ["AGENT_HARNESS"] == "builtin"
            or pytest.fail("Harness override missing")
        )
    )
    monkeypatch.setitem(
        sys.modules, "main_ai_researcher", SimpleNamespace(main_ai_researcher=launch)
    )
    original = os.environ.copy()
    invocation = ["run", "--harness", "builtin"]
    assert research_cli.cli([*invocation, "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["harness"] == plan["effective_harness"] == "builtin"
    launch.assert_not_called()
    assert os.environ == original
    assert research_cli.cli(invocation) == 0
    launch.assert_called_once()
    assert os.environ == original
    assert research_cli.cli(["run", "--harness", "unknown", "--dry-run"]) == 2
    assert "Unknown agent harness" in capsys.readouterr().err


def test_workflow_dispatch_uses_auto_builtin_and_rejects_unavailable_harness(
    cli_environment, monkeypatch, tmp_path
):
    import main_ai_researcher as launcher
    import research_agent

    run_plan = Mock(return_value="done")
    monkeypatch.setattr(
        research_agent, "run_infer_plan", SimpleNamespace(main=run_plan), raising=False
    )
    monkeypatch.setattr(launcher, "ENV_FILE", tmp_path / ".env")
    assert launcher.get_args_research([]).harness == "builtin"
    assert launcher.get_args_research(["--harness", "claude"]).harness == "claude-code"
    monkeypatch.setenv("AGENT_HARNESS", "auto")
    assert (
        launcher.main_ai_researcher("Study", "References", DETAILED_IDEA_MODE) == "done"
    )
    assert run_plan.call_args.args[0].harness == "builtin"
    monkeypatch.setenv("AGENT_HARNESS", "codex")
    with pytest.raises(
        HarnessUnavailableError, match="codex.*unavailable.*Install Codex CLI"
    ):
        launcher.main_ai_researcher("Study", "References", DETAILED_IDEA_MODE)
    run_plan.assert_called_once()


def test_registered_external_adapter_is_available_through_api(
    cli_environment, monkeypatch, capsys
):
    monkeypatch.setattr(
        harness_registry.shutil,
        "which",
        lambda name, *, path=None: "/fixture/bin/codex" if name == "codex" else None,
    )
    assert create_harness("codex", env={}).name == "codex"
    assert resolve_research_harness("codex", env={}) == "codex"
    assert research_cli.cli(["run", "--harness", "codex", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["harness"] == plan["effective_harness"] == "codex"

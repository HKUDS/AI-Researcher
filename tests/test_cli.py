import importlib
import json
import os
import shutil
import subprocess
import sys
from configparser import ConfigParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import global_state
from benchmark_collection import cli as benchmark_cli
from paper_agent import cli as paper_cli
from research_agent import cli as research_cli
from research_agent.inno.environment import local_sandbox
from research_agent.token_budget import TokenBudgetTracker
from research_agent.workflow_config import (
    DETAILED_IDEA_MODE,
    PAPER_MODE,
    REFERENCE_IDEA_MODE,
)

ROOT = Path(__file__).resolve().parents[1]
KEYS = ("OPENAI_API_KEY", "TAVILY_API_KEY", "LLM_API_KEY", "ANTHROPIC_API_KEY")


@pytest.fixture(autouse=True)
def isolated_configuration(monkeypatch, tmp_path):
    for key in (
        *KEYS,
        *research_cli.WORKFLOW_SETTINGS.values(),
        "HARNESS",
        "HARNESS_ARGS",
        "HARNESS_MODEL",
        "HARNESS_TIMEOUT",
        "HARNESS_MAX_TURNS",
        "CHEEP_MODEL",
        "EMBEDDING_MODEL",
        "API_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE_URL",
        "DEEPSEEK_API_BASE",
        "OPENROUTER_API_BASE",
        "TRUSTEDROUTER_API_BASE",
        "OLLAMA_API_BASE",
        "VLLM_API_BASE",
        "SERPER_API_KEY",
        "BING_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
        "LOCAL_PYTHON",
        "BUDGET_WARN_RATIO",
        "TOKEN_USAGE_LOG",
        "WEB_HOST",
        "WEB_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("EXECUTION_MODE", "local")
    monkeypatch.setattr(research_cli, "PROJECT_ROOT", tmp_path)
    vq = tmp_path / "benchmark" / "final" / "vq"
    vq.mkdir(parents=True)
    for filename in ("one_layer_vq.json", "rotation_vq.json"):
        shutil.copyfile(ROOT / "benchmark" / "final" / "vq" / filename, vq / filename)
    monkeypatch.setattr(
        local_sandbox,
        "is_docker_available",
        Mock(side_effect=AssertionError("Docker daemon called")),
    )
    monkeypatch.setattr(global_state, "LAST_USAGE_SUMMARY", None)


def test_declared_console_scripts():
    cfg = ConfigParser()
    cfg.read(ROOT / "setup.cfg", encoding="utf-8")
    scripts = dict(
        line.split(" = ")
        for line in cfg["options.entry_points"]["console_scripts"].splitlines()
        if line
    )
    assert scripts == {
        "ai-researcher": "research_agent.cli:cli",
        "paper-agent": "paper_agent.cli:cli",
        "benchmark": "benchmark_collection.cli:cli",
    }
    for entry in scripts.values():
        module, name = entry.split(":")
        assert callable(getattr(importlib.import_module(module), name))


@pytest.mark.parametrize(
    ("entry", "name"),
    [
        (research_cli.cli, "ai-researcher"),
        (paper_cli.cli, "paper-agent"),
        (benchmark_cli.cli, "benchmark"),
    ],
)
def test_versions(entry, name, capsys, monkeypatch):
    monkeypatch.setattr(research_cli.metadata, "version", Mock(return_value="0.3.0"))
    assert entry(["--version"]) == 0
    assert capsys.readouterr().out == f"{name} 0.3.0\n"


def test_help_and_module_entry_point_without_site_packages(capsys):
    assert research_cli.cli(["--help"]) == 0
    help_text = capsys.readouterr().out
    assert all(command in help_text for command in ("doctor", "run", "paper", "ui"))
    result = subprocess.run(
        [sys.executable, "-S", "-m", "research_agent", "--version"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "ai-researcher 0.3.0\n"
    assert result.stderr == ""


def test_version_fallbacks(monkeypatch, tmp_path):
    monkeypatch.setattr(
        research_cli.metadata,
        "version",
        Mock(side_effect=research_cli.metadata.PackageNotFoundError),
    )
    assert research_cli.package_version() == "0.3.0"
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nversion = "1.2.3"\n', encoding="utf-8"
    )
    assert research_cli.package_version() == "1.2.3"


@pytest.mark.parametrize("as_json", [False, True])
def test_doctor_reads_overlay_and_redacts_all_diagnostics(
    as_json, monkeypatch, capsys, tmp_path
):
    secrets = {key: f"test canary for {key}" for key in KEYS}
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    file_secret = "canary from the env file"
    (tmp_path / ".env").write_text(
        f'OPENAI_API_KEY="{file_secret}"\n'
        "LLM_PROVIDER=anthropic\n"
        "COMPLETION_MODEL=diagnostic-model\n"
        "CHEEP_MODEL=${OPENAI_API_KEY}\n"
        f'LOCAL_PYTHON="{secrets["TAVILY_API_KEY"]}"\n'
        f'TOKEN_USAGE_REPORT_PATH="{file_secret}"\n'
        "API_BASE_URL=https://user-canary:password-canary@host.example/v1?key=query-canary#fragment-canary\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        research_cli.util, "find_spec", lambda name: name if name == "openai" else None
    )
    monkeypatch.setattr(
        research_cli.shutil,
        "which",
        lambda name, *, path=None: f"/bin/{name}" if name == "git" else None,
    )
    original = os.environ.copy()
    assert (
        research_cli.cli(["doctor", "--strict", *(["--json"] if as_json else [])]) == 0
    )
    assert os.environ.copy() == original
    assert (tmp_path / ".env").is_file()
    out, err = capsys.readouterr()
    for value in (
        *secrets.values(),
        file_secret,
        "user-canary",
        "password-canary",
        "query-canary",
        "fragment-canary",
    ):
        assert value not in out + err
    assert err == ""
    sections = ("runtime", "llm", "search", "sandbox", "budget", "harness", "extras", "tools")
    if as_json:
        report = json.loads(out)
        assert tuple(report) == sections
        assert report["runtime"]["env_file_present"] is True
        assert report["runtime"]["python_supported"] is True
        assert report["llm"] == {
            "status": "ok",
            "provider": "openai",
            "completion_model": "diagnostic-model",
            "cheep_model": "[redacted]",
            "embedding_model": "text-embedding-3-small",
            "api_base": "https://host.example/v1",
            "api_key_configured": True,
        }
        assert report["search"]["configured_provider"] == "auto"
        assert "tavily" in report["search"]["resolved_chain"]
        assert report["search"]["api_key_configured"]["tavily"] is True
        assert report["sandbox"]["local_python"] == "[redacted]"
        assert report["sandbox"]["docker_available"] is None
        assert report["budget"]["report_path"] == "[redacted]"
        assert report["extras"]["openai"] and not report["extras"]["gradio"]
        assert report["tools"]["git"] and not report["tools"]["docker"]
    else:
        assert all(f"  {section}:" in out for section in sections)


def test_doctor_invalid_budget_and_execution_mode(monkeypatch, capsys):
    value = "credential-as-invalid-setting"
    monkeypatch.setenv("LLM_API_KEY", value)
    monkeypatch.setenv("MAX_COST_USD", value)
    monkeypatch.setenv("EXECUTION_MODE", value)
    for strict, expected in (([], 0), (["--strict"], 1)):
        assert research_cli.cli(["doctor", "--json", *strict]) == expected
        out, err = capsys.readouterr()
        assert value not in out + err
        report = json.loads(out)
        assert report["budget"]["status"] == report["sandbox"]["status"] == "error"
        assert "MAX_COST_USD" in report["budget"]["message"]
        assert "EXECUTION_MODE" in report["sandbox"]["message"]


@pytest.mark.parametrize(
    ("provider", "base", "result"),
    [
        ("openai", "", 1),
        ("ollama", "", 0),
        ("openai_compatible", "http://127.0.0.1:8000/v1", 0),
    ],
)
def test_doctor_key_requirement(monkeypatch, capsys, provider, base, result):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("API_BASE_URL", base)
    assert research_cli.cli(["doctor", "--strict", "--json"]) == result
    info = json.loads(capsys.readouterr().out)["llm"]
    assert info["api_key_configured"] is False
    if result:
        assert "API key" in info["message"]


@pytest.mark.parametrize(
    ("mode", "code", "effective"), [("docker", 1, "docker"), ("auto", 0, "local")]
)
def test_doctor_checks_docker_only_when_requested(
    monkeypatch, capsys, mode, code, effective
):
    monkeypatch.setenv("EXECUTION_MODE", mode)
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    probe = Mock(return_value=(False, "Docker daemon is unavailable."))
    monkeypatch.setattr(local_sandbox, "is_docker_available", probe)
    assert research_cli.cli(["doctor", "--strict"]) == 0
    probe.assert_not_called()
    capsys.readouterr()
    assert research_cli.cli(["doctor", "--check-docker", "--strict", "--json"]) == code
    probe.assert_called_once_with()
    report = json.loads(capsys.readouterr().out)["sandbox"]
    assert report["configured_mode"] == mode
    assert report["effective_mode"] == effective
    assert report["docker_available"] is False
    if code:
        assert "Start Docker or set EXECUTION_MODE=local" in report["message"]


@pytest.mark.parametrize(
    ("mode", "resolved", "flag", "source"),
    [
        ("plan", DETAILED_IDEA_MODE, "--idea", "idea_source"),
        ("idea", REFERENCE_IDEA_MODE, "--references", "references_source"),
        (DETAILED_IDEA_MODE, DETAILED_IDEA_MODE, "--idea", "idea_source"),
        (REFERENCE_IDEA_MODE, REFERENCE_IDEA_MODE, "--references", "references_source"),
    ],
)
def test_run_dry_run(mode, resolved, flag, source, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "main_ai_researcher", None)
    for as_json in ([], ["--json"]):
        assert (
            research_cli.cli(
                [
                    "run",
                    "--mode",
                    mode,
                    flag,
                    "private research text",
                    "--dry-run",
                    *as_json,
                ]
            )
            == 0
        )
        out, err = capsys.readouterr()
        assert "private research text" not in out + err
        if as_json:
            plan = json.loads(out)
            assert plan["mode"] == resolved
            assert plan[source] == "text"
            assert plan["execution_mode"] == "local"
            assert plan["task_level"] == "task1"
        else:
            assert resolved in out
            assert f"{source}: text" in out


def test_run_uses_benchmark_defaults(capsys):
    assert research_cli.cli(["run", "--dry-run", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["instance_id"] == "one_layer_vq"
    assert report["idea_source"] == report["references_source"] == "benchmark"
    assert research_cli.cli(["run", "--instance-id", "missing", "--dry-run"]) != 0
    assert "benchmark list" in capsys.readouterr().err


def test_run_input_files_and_dispatch(monkeypatch, capsys, tmp_path):
    idea = tmp_path / "idea.txt"
    refs = tmp_path / "references.txt"
    idea.write_text("Pretraining with naïve Bayes", encoding="utf-8")
    refs.write_text("Reference à lire\n", encoding="utf-8")
    log_path = tmp_path / "research.log"
    args = [
        "run",
        "--mode",
        "detailed",
        "--idea-file",
        str(idea),
        "--references-file",
        str(refs),
        "--category",
        "vq",
        "--instance-id",
        "rotation_vq",
        "--task-level",
        "task2",
        "--model",
        "another-model",
        "--provider",
        "ollama",
        "--execution-mode",
        "auto",
        "--search-provider",
        "arxiv",
        "--workplace-name",
        "work",
        "--container-name",
        "container",
        "--port",
        "65535",
        "--cache-path",
        "my_cache",
        "--max-iter-times",
        "3",
        "--max-tokens-budget",
        "200",
        "--max-cost-usd",
        "0.50",
        "--usage-report",
        "usage.jsonl",
        "--log-path",
        str(log_path),
    ]
    assert research_cli.cli([*args, "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["idea_source"] == plan["references_source"] == "file"

    monkeypatch.setenv("PORT", "1234")
    monkeypatch.setenv("COMPLETION_MODEL", "original-model")
    original = os.environ.copy()
    expected_env = {
        "CATEGORY": "vq",
        "INSTANCE_ID": "rotation_vq",
        "TASK_LEVEL": "task2",
        "COMPLETION_MODEL": "another-model",
        "LLM_PROVIDER": "ollama",
        "EXECUTION_MODE": "auto",
        "SEARCH_PROVIDER": "arxiv",
        "WORKPLACE_NAME": "work",
        "CONTAINER_NAME": "container",
        "PORT": "65535",
        "CACHE_PATH": "my_cache",
        "MAX_ITER_TIMES": "3",
        "MAX_TOKENS_BUDGET": "200",
        "MAX_COST_USD": "0.50",
        "TOKEN_USAGE_REPORT_PATH": "usage.jsonl",
    }

    def launch(*args, **kwargs):
        assert {name: os.environ[name] for name in expected_env} == expected_env
        assert not global_state.PRINT_USAGE_SUMMARY.get()
        global_state.LAST_USAGE_SUMMARY = TokenBudgetTracker().snapshot()
        os.environ["RUN_ADDED_SETTING"] = "temporary"

    runner = Mock(side_effect=launch)
    monkeypatch.setitem(
        sys.modules, "main_ai_researcher", SimpleNamespace(main_ai_researcher=runner)
    )
    assert research_cli.cli(args) == 0
    assert os.environ.copy() == original
    assert global_state.PRINT_USAGE_SUMMARY.get()
    runner.assert_called_once_with(
        "Pretraining with naïve Bayes",
        "Reference à lire\n",
        DETAILED_IDEA_MODE,
        log_path=str(log_path),
    )
    assert "Prompt tokens: 0" in capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["--category", "../vq"],
        ["--instance-id", r"dir\one_layer_vq"],
        ["--instance-id", "/tmp/file"],
        ["--port", "65536"],
        ["--port", "nan"],
        ["--max-iter-times", "-1"],
        ["--max-cost-usd", "NaN"],
        ["--max-tokens-budget", "-1"],
        ["--idea", "   "],
        ["--references", "   "],
        ["--idea-file", "missing.txt"],
        ["--idea", "hello", "--idea-file", "idea.txt"],
        ["--references", "hello", "--references-file", "refs.txt"],
        ["--mode", "paper"],
    ],
)
def test_run_rejects_bad_input(args, capsys):
    assert research_cli.cli(["run", "--dry-run", *args]) == 2
    assert capsys.readouterr().err


def test_run_rejects_invalid_inherited_settings(monkeypatch, capsys):
    monkeypatch.setenv("PORT", "0")
    assert research_cli.cli(["run", "--dry-run"]) == 2
    assert "PORT" in capsys.readouterr().err
    monkeypatch.setenv("PORT", "12345")
    monkeypatch.setenv("MAX_COST_USD", "not-cost")
    assert research_cli.cli(["run", "--dry-run"]) == 2
    assert "MAX_COST_USD" in capsys.readouterr().err


def test_run_restores_env_after_failure(monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "test-error-credential")
    original = os.environ.copy()
    runner = Mock(side_effect=RuntimeError("Provider rejected test-error-credential"))
    monkeypatch.setitem(
        sys.modules, "main_ai_researcher", SimpleNamespace(main_ai_researcher=runner)
    )
    assert (
        research_cli.cli(
            [
                "run",
                "--mode",
                "reference",
                "--model",
                "different",
                "--references",
                "paper",
            ]
        )
        == 1
    )
    runner.assert_called_once_with(None, "paper", REFERENCE_IDEA_MODE, log_path=None)
    assert "Provider rejected [redacted]" in capsys.readouterr().err
    assert os.environ.copy() == original


@pytest.mark.parametrize(
    ("entry", "prefix"), [(research_cli.cli, ["paper"]), (paper_cli.cli, [])]
)
def test_paper_dry_run_and_dispatch(entry, prefix, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        research_cli.shutil,
        "which",
        lambda name: "/bin/pdflatex" if name == "pdflatex" else None,
    )
    monkeypatch.setitem(sys.modules, "main_ai_researcher", None)
    assert entry([*prefix, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "pdflatex: true" in out and "bibtex: false" in out

    args = [
        *prefix,
        "--research-field",
        "gnn",
        "--instance-id",
        "gnn_generalization",
        "--model",
        "test-model",
        "--provider",
        "vllm",
        "--max-tokens-budget",
        "10",
        "--max-cost-usd",
        "0.25",
        "--usage-report",
        "paper.json",
        "--log-path",
        str(tmp_path / "paper.log"),
    ]
    assert entry([*args, "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["mode"] == PAPER_MODE
    assert plan["category"] == "gnn"
    assert plan["instance_id"] == "gnn_generalization"
    assert plan["tools"] == {"pdflatex": True, "bibtex": False}

    original = os.environ.copy()

    def launch(*args, **kwargs):
        assert os.environ["CATEGORY"] == "gnn"
        assert os.environ["INSTANCE_ID"] == "gnn_generalization"
        assert os.environ["COMPLETION_MODEL"] == "test-model"
        assert os.environ["LLM_PROVIDER"] == "vllm"
        assert os.environ["MAX_TOKENS_BUDGET"] == "10"
        assert os.environ["MAX_COST_USD"] == "0.25"
        assert os.environ["TOKEN_USAGE_REPORT_PATH"] == "paper.json"

    runner = Mock(side_effect=launch)
    monkeypatch.setitem(
        sys.modules, "main_ai_researcher", SimpleNamespace(main_ai_researcher=runner)
    )
    assert entry(args) == 0
    runner.assert_called_once_with(
        "", "", PAPER_MODE, log_path=str(tmp_path / "paper.log")
    )
    assert os.environ.copy() == original


def test_ui_missing_gradio(monkeypatch, capsys):
    monkeypatch.setattr(research_cli.util, "find_spec", lambda _: None)
    monkeypatch.setitem(sys.modules, "web_ai_researcher", None)
    assert research_cli.cli(["ui", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "host": "127.0.0.1",
        "port": 7039,
        "gradio_installed": False,
    }
    assert research_cli.cli(["ui"]) == 1
    assert 'pip install "ai-researcher[webui]"' in capsys.readouterr().err
    assert research_cli.cli(["ui", "--port", "0"]) == 2
    assert "65535" in capsys.readouterr().err


def test_ui_dispatch_restores_overrides(monkeypatch):
    monkeypatch.setenv("WEB_HOST", "localhost")
    monkeypatch.setenv("WEB_PORT", "9000")
    monkeypatch.setattr(research_cli.util, "find_spec", lambda _: object())
    original = os.environ.copy()

    def launch():
        assert os.environ["WEB_HOST"] == "0.0.0.0"
        assert os.environ["WEB_PORT"] == "8040"

    runner = Mock(side_effect=launch)
    monkeypatch.setitem(sys.modules, "web_ai_researcher", SimpleNamespace(main=runner))
    assert research_cli.cli(["ui", "--host", "0.0.0.0", "--port", "8040"]) == 0
    runner.assert_called_once_with()
    assert os.environ.copy() == original


def test_benchmark_list(capsys):
    assert benchmark_cli.cli(["list"]) == 0
    out = capsys.readouterr().out
    assert all(
        item in out
        for item in (
            "Category",
            "Tasks",
            "Source papers",
            "one_layer_vq",
            "self_discover",
        )
    )
    assert benchmark_cli.cli(["list", "--category", "vq", "--json"]) == 0
    instances = json.loads(capsys.readouterr().out)
    assert {item["category"] for item in instances} == {"vq"}
    selected = next(item for item in instances if item["instance_id"] == "one_layer_vq")
    assert selected["task_count"] == 2
    assert selected["source_paper_count"] > 0


def test_benchmark_show(capsys):
    assert benchmark_cli.cli(["show", "vq", "one_layer_vq"]) == 0
    out = capsys.readouterr().out
    assert "one_layer_vq" in out and "task1" in out and "task2" in out
    assert benchmark_cli.cli(["show", "vq", "one_layer_vq", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["url"].startswith("http")
    assert shown["source_paper_count"] == len(shown["source_papers"])
    assert "Neural discrete representation learning" in shown["source_papers"]
    assert shown["tasks"] == ["task1", "task2"]


@pytest.mark.parametrize(
    "args",
    [
        ["show", "vq", "missing"],
        ["show", "..", "one_layer_vq"],
        ["show", "vq", "../one_layer_vq"],
        ["show", "vq", r"..\one_layer_vq"],
        ["list", "--category", "../vq"],
    ],
)
def test_benchmark_rejects_missing_instances_and_traversal(args, capsys):
    assert benchmark_cli.cli(args) != 0
    assert capsys.readouterr().err


@pytest.mark.parametrize(
    ("command", "filename"),
    [("crawl", "0_crawl_paper.py"), ("graph", "1_create_inno_graph.py")],
)
def test_benchmark_scripts(command, filename, capsys, monkeypatch):
    runner = Mock(return_value=SimpleNamespace(returncode=4))
    monkeypatch.setattr(benchmark_cli.subprocess, "run", runner)
    assert benchmark_cli.cli([command, "--dry-run"]) == 0
    path = ROOT / "benchmark_collection" / filename
    out = capsys.readouterr().out
    assert str(path) in out and "OPENAI_API_KEY" in out
    runner.assert_not_called()

    assert benchmark_cli.cli([command]) == 4
    assert runner.call_args.args == ([sys.executable, str(path)],)
    assert runner.call_args.kwargs["cwd"] == path.parent
    assert runner.call_args.kwargs["env"]["PYTHONPATH"].split(os.pathsep)[0] == str(
        ROOT
    )

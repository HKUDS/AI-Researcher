import asyncio
import json
import os
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import global_state
import main_ai_researcher as launcher
import research_agent
from research_agent import cli
from research_agent.harness import (
    CodexCliHarness,
    HarnessConfig,
    OrchestrationRequest,
    ResearchHarnessOrchestrator,
    parse_stage_selection,
    pipeline_stages,
    run_harness_workflow,
)
from research_agent.harness import orchestrator as workflow
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    use_tracker,
)
from research_agent.workflow_config import DETAILED_IDEA_MODE, REFERENCE_IDEA_MODE

CANARY = "workflow fixture / credential"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture
def benchmark(tmp_path):
    path = tmp_path / "benchmark" / "final" / "fixture" / "case.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "task1": "Benchmark hypothesis",
                "source_papers": [{"reference": "Fixture paper"}],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def codex(tmp_path):
    binary = tmp_path / "codex"
    binary.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""
            import json
            import os
            import sys
            import tomllib
            from pathlib import Path

            args = sys.argv[1:]
            stage = os.environ["AI_RESEARCHER_STAGE"]
            secret = os.environ["FIXTURE_TOKEN"]
            overrides = [args[index + 1] for index, arg in enumerate(args) if arg == "-c"]
            config = tomllib.loads("\\n".join(overrides))
            Path(f"call-{stage}.json").write_text(json.dumps({
                "args": args[:3], "prompt": sys.stdin.read(), "config": config,
                "cwd": str(Path.cwd()),
            }), encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": f"session-{stage}"}))
            print(json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": f"{stage} output {secret}"},
            }))
            if stage == os.getenv("FIXTURE_FAIL_STAGE"):
                print(json.dumps({"type": "turn.failed", "error": f"fixture failure {secret}"}))
                sys.exit(7)
            if stage == "implement":
                Path("experiment_results.md").write_text("Measured results", encoding="utf-8")
            print(json.dumps({
                "type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2},
            }))
        """),
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary


@pytest.fixture
def env(codex):
    return {
        "PATH": str(codex.parent),
        "FIXTURE_TOKEN": CANARY,
        "TOKEN_USAGE_LOG": "false",
        "LLM_PROVIDER": "openai",
        "OPENAI_API_KEY": CANARY,
        "CATEGORY": "fixture",
        "INSTANCE_ID": "case",
    }


@pytest.fixture
def request_spec(tmp_path, benchmark):
    return OrchestrationRequest(
        DETAILED_IDEA_MODE,
        "fixture",
        "case",
        benchmark,
        tmp_path / "work",
        harness="codex",
        log_path=tmp_path / "logs" / "workflow.log",
    )


@pytest.fixture
def extra_skills(tmp_path):
    directory = tmp_path / "skills"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\nname: literature-survey\ndescription: Fixture survey\nstage: survey\n---\n"
        "Use the custom survey protocol.\n",
        encoding="utf-8",
    )
    extra = directory / "checklist"
    extra.mkdir()
    (extra / "SKILL.md").write_text(
        "---\nname: survey-checklist\ndescription: Fixture checklist\nstage: survey\n---\n"
        "Check the survey citations.\n",
        encoding="utf-8",
    )
    return directory


@pytest.mark.parametrize(
    ("mode", "stages", "skill_stages"),
    [
        (
            "plan",
            ("survey", "plan", "implement", "analyze"),
            ("survey", "plan", "implement", "paper"),
        ),
        (
            DETAILED_IDEA_MODE,
            ("survey", "plan", "implement", "analyze"),
            ("survey", "plan", "implement", "paper"),
        ),
        (
            "idea",
            ("survey", "idea", "plan", "implement", "analyze"),
            ("survey", "idea", "plan", "implement", "paper"),
        ),
        (
            REFERENCE_IDEA_MODE,
            ("survey", "idea", "plan", "implement", "analyze"),
            ("survey", "idea", "plan", "implement", "paper"),
        ),
    ],
)
def test_pipeline_modes_and_stage_order(mode, stages, skill_stages):
    specs = pipeline_stages(mode)
    assert tuple(spec.name for spec in specs) == stages
    assert tuple(spec.skill_stage for spec in specs) == skill_stages
    assert [
        spec.name
        for spec in pipeline_stages(
            mode, parse_stage_selection(" PLAN , survey, plan ")
        )
    ] == ["survey", "plan"]
    assert isinstance(specs[-1].to_dict()["expected_artifacts"], list)


@pytest.mark.parametrize(
    "selection", [(), (" ",), ("survey", ""), ("idea",), ("paper",)]
)
def test_pipeline_rejects_invalid_plan_stages(selection):
    with pytest.raises(ValueError, match="survey, plan, implement, analyze"):
        pipeline_stages("plan", selection)


def test_parse_empty_stages_and_reject_invalid_mode():
    assert parse_stage_selection(None) is None
    assert parse_stage_selection("  ") is None
    assert parse_stage_selection([" survey ", "PLAN"]) == ("survey", "plan")
    assert parse_stage_selection("survey,,plan") == ("survey", "", "plan")
    with pytest.raises(ValueError, match="Choose plan or idea"):
        pipeline_stages("paper")


@pytest.mark.parametrize(
    ("attach", "allow"), [(True, False), (True, True), (False, False)]
)
def test_codex_workflow_artifacts_and_stage_configuration(
    request_spec,
    env,
    extra_skills,
    tmp_path,
    monkeypatch,
    attach,
    allow,
):
    work = request_spec.workplace_root
    dataset = tmp_path / "benchmark" / "process" / "dataset_candidate" / "fixture"
    dataset.mkdir(parents=True)
    (dataset / "fixture.txt").write_text("data", encoding="utf-8")
    monkeypatch.setattr(workflow, "PROJECT_ROOT", tmp_path)
    existing = tmp_path / "instructions.md"
    existing.write_text("Shared instructions.", encoding="utf-8")
    config = HarnessConfig(
        harness="codex",
        skill_paths=(existing, extra_skills / "SKILL.md"),
        mcp_servers={"existing": {"command": "fixture-helper"}},
    )
    # The explicitly configured copy of the survey skill is deduplicated in that stage.
    adapter = CodexCliHarness(config)
    events = []
    request = replace(
        request_spec,
        attach_mcp=attach,
        allow_mcp_exec=allow,
        extra_skill_dirs=(extra_skills,),
    )
    tracker = TokenBudgetTracker.from_env(env)
    with use_tracker(tracker):
        result = ResearchHarnessOrchestrator(adapter, env, events.append).run(request)
    assert (
        result.ok and result.mcp_attached is attach and result.allow_mcp_exec is allow
    )
    assert result.final_output == "analyze output [redacted]"
    assert (work / "dataset_candidate" / "fixture.txt").read_text() == "data"
    assert adapter.config is config
    assert config.workplace is None
    assert config.mcp_servers == {"existing": {"command": "fixture-helper"}}
    assert config.skill_paths == (existing, extra_skills / "SKILL.md")
    assert [outcome.stage for outcome in result.stages] == [
        "survey",
        "plan",
        "implement",
        "analyze",
    ]
    assert result.stages[0].skills_used == [
        "instructions",
        "literature-survey",
        "survey-checklist",
    ]
    assert "paper-writing" in result.stages[-1].skills_used
    assert result.stages[2].artifacts == ["experiment_results.md"]
    assert result.usage_snapshot["total_tokens"] == 20
    assert [event.data["stage"] for event in events if event.kind == "start"] == [
        outcome.stage for outcome in result.stages
    ]

    for index, outcome in enumerate(result.stages):
        assert outcome.ok
        assert outcome.session_id == f"session-{outcome.stage}"
        assert outcome.usage.total_tokens == 5
        assert (
            Path(outcome.output_file).read_text()
            == f"{outcome.stage} output [redacted]"
        )
        call = read_json(work / f"call-{outcome.stage}.json")
        assert call["cwd"] == str(work)
        assert call["args"][0] == "exec"
        if index:
            assert call["args"][1:3] == ["resume", result.stages[index - 1].session_id]
            assert f"stages/{result.stages[index - 1].stage}.md" in call["prompt"]
            assert "survey-checklist" not in call["prompt"]
        servers = call["config"]["mcp_servers"]
        assert servers["existing"] == {"command": "fixture-helper"}
        assert ("ai-researcher" in servers) is attach
        assert ("The ai-researcher MCP server" in call["prompt"]) is attach
        if attach:
            args = servers["ai-researcher"]["args"]
            assert args[:5] == ["-m", "research_agent", "mcp", "serve", "--workspace"]
            assert str(work) in args and str(extra_skills) in args
            assert ("--allow-exec" in args) is allow

    prompt = read_json(work / "call-survey.json")["prompt"]
    assert prompt.count("Use the custom survey protocol.") == 1
    assert "Find and compare evidence" not in prompt
    assert all(
        text in prompt
        for text in ("Benchmark hypothesis", "Fixture paper", "fixture/case")
    )
    assert "stages/analyze.md" in Path(result.summary_path).read_text()
    assert read_json(Path(result.manifest_path)) == result.to_dict()
    log = request.log_path.read_text()
    assert "survey started" in log and "analyze completed" in log
    assert CANARY not in log + Path(result.summary_path).read_text() + json.dumps(
        result.to_dict()
    )
    assert CANARY not in json.dumps([event.to_dict() for event in events])


def test_override_inputs_disable_resume_and_preserve_explicit_mcp(request_spec, env):
    existing = {"ai-researcher": {"command": "fixture-science", "args": ["custom"]}}
    adapter = CodexCliHarness(HarnessConfig(harness="codex", mcp_servers=existing))
    request = replace(
        request_spec,
        mode="idea",
        stages=("idea", "survey"),
        idea="Explicit hypothesis",
        references="Explicit reference",
        reuse_session=False,
    )
    result = ResearchHarnessOrchestrator(adapter, env).run(request)
    assert result.ok and result.mcp_attached
    for outcome in result.stages:
        call = read_json(request.workplace_root / f"call-{outcome.stage}.json")
        assert "resume" not in call["args"]
        assert call["config"]["mcp_servers"] == existing
        assert (
            "Explicit hypothesis" in call["prompt"]
            and "Explicit reference" in call["prompt"]
        )
        assert "Benchmark hypothesis" not in call["prompt"]


def test_async_workflow_delegates_to_thread(request_spec, env, monkeypatch):
    tracker = TokenBudgetTracker.from_env(env)
    request = replace(request_spec, stages=("survey",))
    orchestrator = ResearchHarnessOrchestrator(env=env)
    to_thread = AsyncMock(side_effect=lambda run, request: run(request))
    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    with use_tracker(tracker):
        result = asyncio.run(orchestrator.arun(request))
    to_thread.assert_awaited_once_with(orchestrator.run, request)
    assert result.ok and result.usage_snapshot["total_tokens"] == 5


def test_attached_mcp_server_starts_from_workspace(request_spec, env, extra_skills):
    request = replace(
        request_spec, stages=("survey",), extra_skill_dirs=(extra_skills,)
    )
    assert run_harness_workflow(request, env=env).ok
    call = read_json(request.workplace_root / "call-survey.json")
    server = call["config"]["mcp_servers"]["ai-researcher"]
    query = {"jsonrpc": "2.0", "method": "resources/list", "id": 1}
    completed = subprocess.run(
        [server["command"], *server["args"]],
        input=json.dumps(query) + "\n",
        cwd=request.workplace_root,
        env=server["env"],
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    resources = json.loads(completed.stdout)["result"]["resources"]
    assert "skill://survey-checklist" in {resource["uri"] for resource in resources}


def test_stage_failure_stops_pipeline_and_redacts_detail(request_spec, env):
    result = run_harness_workflow(
        request_spec, env={**env, "FIXTURE_FAIL_STAGE": "plan"}
    )
    assert result.status == "failed" and not result.ok
    assert result.stages[-1].exit_code == 7 and not result.stages[-1].ok
    manifest = read_json(request_spec.workplace_root / "run_manifest.json")
    assert manifest == result.to_dict()
    assert manifest["metadata"] == {
        "failed_stage": "plan",
        "error": "fixture failure [redacted]",
    }
    assert [stage["stage"] for stage in manifest["stages"]] == ["survey", "plan"]
    assert not (request_spec.workplace_root / "call-implement.json").exists()
    assert not (request_spec.workplace_root / "research_summary.md").exists()
    assert CANARY not in request_spec.log_path.read_text()


def test_budget_exhaustion_persists_partial_manifest(request_spec, env):
    tracker = TokenBudgetTracker.from_env({**env, "MAX_TOKENS_BUDGET": "10"})
    with use_tracker(tracker), pytest.raises(BudgetExceededError) as caught:
        run_harness_workflow(request_spec, env=env)
    assert caught.value.snapshot["total_tokens"] == 10
    work = request_spec.workplace_root
    manifest = read_json(work / "run_manifest.json")
    assert manifest["status"] == "budget_exceeded"
    assert manifest["metadata"]["failed_stage"] == "plan"
    assert manifest["usage_snapshot"]["total_tokens"] == 10
    assert [stage["stage"] for stage in manifest["stages"]] == ["survey"]
    assert (work / "call-plan.json").exists()
    assert not (work / "call-implement.json").exists()
    assert "budget reached" in request_spec.log_path.read_text()


@pytest.fixture
def launch_environment(env, benchmark, tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", env.copy())
    monkeypatch.setattr(launcher, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(launcher, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    (tmp_path / "research_agent").mkdir()


@pytest.mark.parametrize("harness", ["codex", "auto"])
def test_launcher_builtin_and_external_workflows(
    launch_environment, tmp_path, monkeypatch, harness
):
    legacy = Mock(return_value="legacy")
    monkeypatch.setattr(
        research_agent, "run_infer_plan", SimpleNamespace(main=legacy), raising=False
    )
    monkeypatch.setenv("AGENT_HARNESS", "builtin")
    assert (
        launcher.main_ai_researcher("idea", "references", DETAILED_IDEA_MODE)
        == "legacy"
    )
    assert legacy.call_args.args[1:] == ("idea", "references")
    assert legacy.call_args.args[0].harness == "builtin"
    assert not (tmp_path / "research_agent" / "workplace_paper").exists()

    cwd = Path.cwd()
    monkeypatch.setenv("AGENT_HARNESS", harness)
    if harness == "auto":
        unrelated = tmp_path / "other-cli"
        unrelated.write_text(
            f"#!{sys.executable}\nraise SystemExit(99)\n", encoding="utf-8"
        )
        unrelated.chmod(0o700)
        monkeypatch.setenv("HARNESS_BIN", str(unrelated))
    monkeypatch.setenv("WORKPLACE_NAME", "experiments")
    monkeypatch.setenv("HARNESS_STAGES", "plan,survey")
    monkeypatch.setenv("HARNESS_ATTACH_MCP", "false")
    assert (
        launcher.main_ai_researcher(None, None, DETAILED_IDEA_MODE)
        == "plan output [redacted]"
    )
    assert global_state.LAST_USAGE_SUMMARY["by_source"]["codex"]["total_tokens"] == 10
    legacy.assert_called_once()
    parent = (
        tmp_path
        / "research_agent"
        / "workplace_paper"
        / "harness"
        / "fixture"
        / "case"
        / "experiments"
    )
    (manifest_path,) = parent.glob("run-*/run_manifest.json")
    manifest = read_json(manifest_path)
    assert manifest["status"] == "completed" and manifest["mcp_attached"] is False
    assert [stage["stage"] for stage in manifest["stages"]] == ["survey", "plan"]
    assert Path.cwd() == cwd
    assert not global_state.RUN_LOCK.locked()

    monkeypatch.setenv("FIXTURE_FAIL_STAGE", "plan")
    with pytest.raises(
        RuntimeError,
        match=r"codex failed during the plan stage: fixture failure \[redacted\]",
    ):
        launcher.main_ai_researcher(None, None, DETAILED_IDEA_MODE)
    assert global_state.LAST_USAGE_SUMMARY["total_tokens"] == 5
    assert not global_state.RUN_LOCK.locked()
    assert len(list(parent.glob("run-*/run_manifest.json"))) == 2


def test_cli_dry_run_and_launch_restore_environment(
    launch_environment,
    extra_skills,
    tmp_path,
    capsys,
    monkeypatch,
):
    monkeypatch.setenv("HARNESS_STAGES", "implement")
    monkeypatch.setenv("HARNESS_ATTACH_MCP", "true")
    monkeypatch.setenv("HARNESS_MCP_ALLOW_EXEC", "false")
    original = os.environ.copy()
    base = [
        "run",
        "--harness",
        "codex",
        "--stages",
        "survey,plan",
        "--allow-mcp-exec",
        "--skills-dir",
        str(extra_skills),
    ]
    for no_mcp in ([], ["--no-mcp"]):
        assert (
            cli.cli(
                [
                    *base,
                    *no_mcp,
                    "--dry-run",
                    "--json",
                    "--log-path",
                    str(tmp_path / CANARY),
                ]
            )
            == 0
        )
        out = capsys.readouterr().out
        plan = json.loads(out)
        assert plan["harness"] == plan["effective_harness"] == "codex"
        assert plan["stages"] == ["survey", "plan"]
        assert plan["execution_mode"] == "local"
        assert plan["mcp_attached"] is (not no_mcp)
        assert plan["allow_mcp_exec"] is True
        assert plan["skills"] == {
            "survey": ["literature-survey", "survey-checklist"],
            "plan": ["experiment-design"],
        }
        assert CANARY not in out and "[redacted]" in plan["log_path"]
        assert os.environ == original

    assert cli.cli([*base, "--no-mcp", "--dry-run"]) == 0
    assert 'stages: ["survey", "plan"]' in capsys.readouterr().out
    assert not (tmp_path / "research_agent" / "workplace_paper").exists()
    for flags in ([], ["--dry-run"]):
        assert cli.cli([*base, "--stages", f"survey,{CANARY}", *flags]) == 2
        error = capsys.readouterr().err
        assert (
            "Choose from survey, plan, implement, analyze" in error
            and CANARY not in error
        )

    assert cli.cli([*base, "--no-mcp"]) == 0
    out = capsys.readouterr().out
    assert (
        "plan output [redacted]" in out
        and "Prompt tokens: 6" in out
        and CANARY not in out
    )
    assert os.environ == original
    (manifest_path,) = (tmp_path / "research_agent" / "workplace_paper").rglob(
        "run_manifest.json"
    )
    manifest = read_json(manifest_path)
    assert manifest["allow_mcp_exec"] is True and manifest["mcp_attached"] is False


def test_preserves_harness_authored_stage_note_and_tracks_workspace_files(
    request_spec, env, tmp_path
):
    binary = tmp_path / "codex-writer"
    binary.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""
            import json
            import os
            import sys
            from pathlib import Path

            sys.stdin.read()
            stage = os.environ["AI_RESEARCHER_STAGE"]
            secret = os.environ["FIXTURE_TOKEN"]
            Path(f"stages/{stage}.md").write_text(
                f"# Full {stage} report\\n\\nDetailed findings ({secret}).\\n",
                encoding="utf-8",
            )
            Path("experiment.py").write_text("print('ok')\\n", encoding="utf-8")
            Path("results.json").write_text('{"acc": 0.9}\\n', encoding="utf-8")
            print(json.dumps({"type": "thread.started", "thread_id": "t-writer"}))
            print(json.dumps({
                "type": "item.completed",
                "item": {"type": "agent_message", "text": f"Saved to stages/{stage}.md."},
            }))
            print(json.dumps({
                "type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3},
            }))
        """),
        encoding="utf-8",
    )
    binary.chmod(0o700)
    adapter = CodexCliHarness(HarnessConfig(harness="codex", binary=str(binary)))
    request = replace(
        request_spec,
        stages=("survey",),
        checkpoint_dir=tmp_path / "checkpoints",
        run_id="authored-stage",
    )
    result = ResearchHarnessOrchestrator(adapter, env).run(request)
    assert result.ok
    stage = result.stages[0]
    expected = "# Full survey report\n\nDetailed findings ([redacted]).\n"
    assert stage.output_text == expected
    assert Path(stage.output_file).read_text(encoding="utf-8") == expected
    assert CANARY not in Path(stage.output_file).read_text(encoding="utf-8")
    assert stage.metadata["workspace_files"] == ["experiment.py", "results.json"]
    assert expected in Path(result.summary_path).read_text(encoding="utf-8")


def test_launcher_external_honors_local_root(launch_environment, tmp_path, monkeypatch):
    custom_root = tmp_path / "external-runs"
    monkeypatch.setenv("AGENT_HARNESS", "codex")
    monkeypatch.setenv("LOCAL_ROOT", str(custom_root))
    monkeypatch.setenv("HARNESS_STAGES", "survey")
    monkeypatch.setenv("HARNESS_ATTACH_MCP", "false")
    assert (
        launcher.main_ai_researcher(None, None, DETAILED_IDEA_MODE)
        == "survey output [redacted]"
    )
    assert not (tmp_path / "research_agent" / "workplace_paper").exists()
    (manifest_path,) = custom_root.rglob("run_manifest.json")
    assert read_json(manifest_path)["status"] == "completed"

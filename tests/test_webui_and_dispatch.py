import asyncio
import os
import runpy
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

import global_state
import main_ai_researcher as launcher
import paper_agent
import research_agent

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setitem(sys.modules, "gradio", ModuleType("gradio"))
    handlers = runpy.run_path(str(ROOT / "web_ai_researcher.py"))
    web_globals = handlers["run_ai_researcher"].__globals__
    monkeypatch.setitem(web_globals, "load_env_vars", Mock())
    return web_globals


@pytest.fixture
def runners(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / "research_agent").mkdir(parents=True)
    monkeypatch.setattr(launcher, "PROJECT_DIR", project)
    monkeypatch.setattr(launcher, "ENV_FILE", project / ".env")
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setitem(sys.modules, "research_agent.constant", SimpleNamespace(COMPLETION_MODEL="offline-model"))

    def check_running(*args):
        assert global_state.INIT_FLAG is True
        assert global_state.START_FLAG is True
        assert global_state.INTERACTIVE_CACHE.get() is False
        assert Path.cwd() == project / "research_agent"
        return args[0].model

    plan = Mock(side_effect=check_running)
    idea = Mock(side_effect=check_running)
    monkeypatch.setattr(research_agent, "run_infer_plan", SimpleNamespace(main=plan), raising=False)
    monkeypatch.setattr(research_agent, "run_infer_idea", SimpleNamespace(main=idea), raising=False)

    async def write(field, instance):
        await asyncio.sleep(0)
        assert global_state.START_FLAG is True
        assert Path.cwd() == project
        return field, instance

    monkeypatch.setattr(paper_agent, "writing", SimpleNamespace(writing=write), raising=False)
    return plan, idea


@pytest.mark.parametrize("mode", ["Method Design", "Detailed Idea Description", "Reference-Based Ideation"])
def test_research_mode_routes_to_the_right_runner(runners, mode):
    plan, idea = runners
    assert launcher.main_ai_researcher("idea", "papers", mode) == "offline-model"
    if mode == "Reference-Based Ideation":
        assert idea.call_args.args[1:] == ("papers",)
        plan.assert_not_called()
    else:
        assert plan.call_args.args[1:] == ("idea", "papers")
        idea.assert_not_called()
    assert global_state.START_FLAG is global_state.INIT_FLAG is False


def test_paper_mode_does_not_require_a_question(web, runners):
    result, _, status = web["run_ai_researcher"]("", "", "Paper Generation Agent")
    assert result == (launcher.DEFAULT_CATEGORY, launcher.DEFAULT_INSTANCE_ID)
    assert status == "✅ Successfully completed"


def test_unknown_mode_and_invalid_setting_release_the_dispatch_lock(runners, monkeypatch):
    with pytest.raises(ValueError, match="Unsupported research mode"):
        launcher.main_ai_researcher("", "", "Unknown")
    monkeypatch.setenv("PORT", "wrong")
    with pytest.raises(ValueError, match="PORT must be an integer"):
        launcher.main_ai_researcher("idea", "papers", "Method Design")
    assert global_state.START_FLAG is global_state.INIT_FLAG is False
    assert global_state.INTERACTIVE_CACHE.get() is True
    assert not global_state.RUN_LOCK.locked()


def test_running_dispatch_rejects_second_run_and_retains_owner_state(runners):
    plan, _ = runners

    def nested(*_):
        with pytest.raises(RuntimeError, match="already in progress"):
            launcher.main_ai_researcher("idea", "papers", "Method Design")
        assert global_state.START_FLAG is global_state.INIT_FLAG is True

    plan.side_effect = nested
    launcher.main_ai_researcher("idea", "papers", "Method Design")
    assert global_state.START_FLAG is global_state.INIT_FLAG is False
    assert not global_state.RUN_LOCK.locked()


def test_gradio_stream_reports_error_and_allows_a_second_run(web, runners, monkeypatch):
    plan, _ = runners
    cwd = Path.cwd()
    plan.side_effect = RuntimeError("failed <during setup>")
    monkeypatch.setitem(web, "get_latest_logs", lambda state, offset, **_: ([("Prompt", "Log")], offset + 1))

    failed = list(web["process_with_live_logs"]("idea", "papers", "Method Design", [], 0))

    assert "Processing..." in failed[0][1]
    state, status, logs, _, cursor = failed[-1]
    assert "status-error" in status
    assert "failed &lt;during setup&gt;" in status
    assert state == logs == [("Prompt", "Log")]
    assert cursor > 0
    assert global_state.START_FLAG is global_state.INIT_FLAG is False
    assert Path.cwd() == cwd

    plan.side_effect = None
    succeeded = list(web["process_with_live_logs"]("idea", "papers", "Method Design", state, cursor))
    assert "status-success" in succeeded[-1][1]
    assert succeeded[-1][0] == state


def test_gradio_reports_validation_and_survives_a_log_failure(web, monkeypatch):
    log_reader = Mock(side_effect=ValueError("broken log"))
    monkeypatch.setitem(web, "get_latest_logs", log_reader)

    updates = list(web["process_with_live_logs"](" ", "", "Method Design", [], 0))

    assert "status-error" in updates[-1][1]
    assert "A research idea is required" in updates[-1][1]
    web["load_env_vars"].assert_not_called()

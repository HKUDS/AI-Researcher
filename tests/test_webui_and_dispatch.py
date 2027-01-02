import asyncio
import os
import runpy
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from dotenv import dotenv_values

import global_state
import main_ai_researcher as launcher
import paper_agent
import research_agent
from research_agent.checkpoints import CheckpointStore
from research_agent.token_budget import TokenBudgetTracker, get_active_tracker

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def web(monkeypatch, tmp_path):
    gradio = ModuleType("gradio")
    gradio.Error = type("Error", (Exception,), {})
    monkeypatch.setitem(sys.modules, "gradio", gradio)
    handlers = runpy.run_path(str(ROOT / "web_ai_researcher.py"))
    web_globals = handlers["run_ai_researcher"].__globals__
    monkeypatch.setitem(web_globals, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setitem(web_globals, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setitem(web_globals, "PROJECT_DIR", tmp_path)
    monkeypatch.setitem(web_globals, "LAUNCH_DIR", tmp_path)
    monkeypatch.setitem(web_globals, "LOG_POLL_SECONDS", 0.02)
    monkeypatch.setattr(global_state, "LAST_PAPER_PDF", None)
    monkeypatch.setattr(global_state, "PAPER_FALLBACK_AVAILABLE", True)
    return web_globals


@pytest.fixture
def runners(monkeypatch, tmp_path):
    project = tmp_path / "project"
    (project / "research_agent").mkdir(parents=True)
    monkeypatch.setattr(launcher, "PROJECT_DIR", project)
    monkeypatch.setattr(launcher, "ENV_FILE", project / ".env")
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setenv("COMPLETION_MODEL", "offline-model")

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
    message = {"role": "assistant", "content": "Log"}
    monkeypatch.setitem(web, "get_latest_logs", lambda state, offset, **_: ([message], offset + 1))

    failed = list(web["process_with_live_logs"]("idea", "papers", "Method Design"))

    assert "Processing..." in failed[0][0]
    status, logs = failed[-1]
    assert "status-error" in status
    assert "failed &lt;during setup&gt;" in status
    assert logs == [message]
    assert global_state.START_FLAG is global_state.INIT_FLAG is False
    assert Path.cwd() == cwd

    plan.side_effect = None
    succeeded = list(web["process_with_live_logs"]("idea", "papers", "Method Design"))
    assert "status-success" in succeeded[-1][0]
    assert succeeded[-1][1] == [message]


def test_gradio_reports_validation_without_starting_a_run(web, monkeypatch):
    log_reader = Mock(side_effect=ValueError("broken log"))
    monkeypatch.setitem(web, "get_latest_logs", log_reader)

    updates = list(web["process_with_live_logs"](" ", "", "Method Design"))

    assert "status-error" in updates[-1][0]
    assert "A research idea is required" in updates[-1][0]
    log_reader.assert_not_called()


def test_parse_logs_incrementally_streams_external_harness_lines(web):
    parse = web["parse_logs_incrementally"]
    lines = [
        "[codex] survey started.",
        "[codex] survey completed. Output: stages/survey.md",
    ]
    messages, consumed = parse(lines, [])
    assert consumed == 2
    assert messages == [
        {"role": "assistant", "content": "**[codex]** survey started."},
        {
            "role": "assistant",
            "content": "**[codex]** survey completed. Output: stages/survey.md",
        },
    ]
    more, consumed_next = parse(
        ["[codex] Research workflow completed."], messages, final=True
    )
    assert consumed_next == 1
    assert len(more) == 3
    assert web["is_api_related"]("LOCAL_ROOT")


def test_harness_settings_respect_shell_precedence_and_mask_credentials(
    web,
    monkeypatch,
    tmp_path,
    caplog,
):
    monkeypatch.setattr(os, "environ", {})
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_HARNESS", "auto")
    monkeypatch.setenv("OPENAI_API_KEY", "shell-only-secret")
    path = web["ENV_FILE"]
    path.write_text(
        "# Keep these settings\nOPENAI_API_KEY='dotenv-only-secret'\n"
        "API_BASE_URL='https://example.test/dotenv-only-secret'\nAGENT_HARNESS=pi\n",
    )
    initial_env = dict(os.environ)
    rows, summary, *settings = web["refresh_harness_status"]()
    assert {row[0] for row in rows} == {
        "builtin",
        "claude-code",
        "codex",
        "pi",
        "openharness",
    }
    assert next(row[1] for row in rows if row[0] == "codex") == "Yes"
    assert "Configured harness: auto" in summary
    assert "Effective harness: codex" in summary
    assert "codex: codex" in summary
    assert settings == ["auto", "", True, False]
    assert str(tmp_path) not in summary

    saved = web["apply_harness_settings"]("Claude_Code", "Survey, plan", False, True)
    assert "saved to .env" in saved[0]
    assert saved[3:7] == ("auto", "survey,plan", False, True)
    assert dotenv_values(path) == {
        "AGENT_HARNESS": "claude-code",
        "HARNESS_STAGES": "survey,plan",
        "HARNESS_ATTACH_MCP": "false",
        "HARNESS_MCP_ALLOW_EXEC": "true",
        "OPENAI_API_KEY": "dotenv-only-secret",
        "API_BASE_URL": "https://example.test/dotenv-only-secret",
    }
    assert path.read_text().startswith("# Keep these settings\n")
    for secret in ("dotenv-only-secret", "shell-only-secret"):
        assert secret not in repr(saved) + repr(rows) + summary + caplog.text
    assert dict(os.environ) == initial_env

    cleared = web["apply_harness_settings"]("builtin", " ", True, False)
    assert "saved to .env" in cleared[0]
    assert "HARNESS_STAGES" not in dotenv_values(path)


@pytest.mark.parametrize(
    ("harness", "stages", "message"),
    [
        ("bad <harness>", "survey", "Unknown agent harness"),
        ("codex", "survey,<script>", "Invalid stage selection"),
        ("codex", "survey,", "Invalid stage selection"),
    ],
)
def test_invalid_harness_settings_leave_dotenv_unchanged(web, harness, stages, message):
    path = web["init_env_file"]()
    before = path.read_bytes()
    result = web["apply_harness_settings"](harness, stages, True, False)
    assert message in result[0]
    assert "<script>" not in result[0]
    assert path.read_bytes() == before


@pytest.fixture
def saved_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    directory = tmp_path / "saved"
    store = CheckpointStore(directory)
    request = {
        "mode": "idea",
        "category": "vq",
        "instance_id": "saved-case",
        "harness": "codex",
        "execution_mode": "local",
        "task_level": "task2",
        "harness_model": "saved-model",
        "harness_provider": "openai",
        "attach_mcp": False,
        "allow_mcp_exec": False,
        "reuse_session": True,
        "extra_skill_dirs": [],
        "stages": ["survey", "plan"],
        "instance_path": str(tmp_path / "saved-case.json"),
        "idea": None,
        "references": "Saved reference",
    }
    usage = TokenBudgetTracker().snapshot()
    usage.update(prompt_tokens=7, completion_tokens=3, total_tokens=10)
    with store.run_lease(
        "saved-run", "fingerprint", request=request, workplace=tmp_path / "workplace"
    ) as token:
        store.save_progress(
            "saved-run",
            token,
            status="failed",
            usage=usage,
            metadata={"error": "<script>checkpoint-secret</script>"},
            stage={
                "stage": "survey",
                "status": "completed",
                "exit_code": 0,
                "output_file": "stages/survey.md",
                "artifacts": ["checkpoint-secret.txt"],
            },
        )
    return store, request


def test_missing_and_unsafe_checkpoint_directories_do_not_create_files(web, tmp_path):
    default = tmp_path / "checkpoints"
    assert web["_resolve_checkpoint_dir"](" ") == default
    rows, status = web["refresh_checkpoints_table"]()
    assert rows == [] and "No saved checkpoints found in" in status
    assert not default.exists()
    web["ENV_FILE"].write_text("CHECKPOINT_DIR=configured\n")
    assert web["_resolve_checkpoint_dir"]() == tmp_path / "configured"
    empty = tmp_path / "empty"
    empty.mkdir()
    assert web["refresh_checkpoints_table"](str(empty))[0] == []
    assert list(empty.iterdir()) == []
    invalid = web["refresh_checkpoints_table"]("/")
    assert invalid[0] == [] and "dedicated directory" in invalid[1]
    assert (
        "must be a directory"
        in web["refresh_checkpoints_table"](str(web["ENV_FILE"]))[1]
    )
    assert "Enter a checkpoint run ID" in web["inspect_checkpoint_run"]("")


def test_checkpoint_management_uses_saved_rows_and_redacts_details(
    web, saved_checkpoint
):
    store, _ = saved_checkpoint
    directory = str(store.directory)
    web["ENV_FILE"].write_text(
        f"OPENAI_API_KEY=checkpoint-secret\nGEMINI_API_KEY=saved-case\nCHECKPOINT_DIR={directory}\n"
    )
    rows, status = web["refresh_checkpoints_table"]()
    assert rows[0][:-1] == [
        "saved-run",
        "failed",
        "codex",
        "vq / [redacted]",
        "1/2",
        10,
    ]
    assert "Found 1 saved checkpoint" in status
    detail = web["inspect_checkpoint_run"]("saved-run")
    for text in (
        "Completed stages** survey",
        "Remaining stages** plan",
        "stages/survey.md",
        "Total: 10",
        "[redacted]",
        "&lt;script&gt;",
    ):
        assert text in detail.replace(r"\[", "[").replace(r"\]", "]")
    assert "checkpoint-secret" not in detail and "<script>" not in detail
    assert "saved-case" not in detail
    assert "does not exist" in web["inspect_checkpoint_run"]("unknown", directory)

    with store.run_lease("saved-run", "fingerprint", resume=True):
        locked_rows, locked = web["delete_checkpoint_run"]("saved-run", directory)
        assert locked_rows[0][0] == "saved-run"
        assert "owned by an active process" in locked
    rows, status = web["delete_checkpoint_run"]("saved-run", directory)
    assert rows == [] and "Deleted checkpoint saved-run" in status
    assert "does not exist" in web["delete_checkpoint_run"]("saved-run", directory)[1]


def test_resume_reports_missing_runs_and_rejects_concurrency(web, saved_checkpoint):
    store, _ = saved_checkpoint
    resume = web["resume_checkpoint_with_live_logs"]
    assert "Enter a checkpoint run ID" in list(resume(" "))[0][0]
    assert "does not exist" in list(resume("absent", str(store.directory)))[0][0]
    lock = web["RUN_BUTTON_LOCK"]
    with lock:
        assert (
            "already in progress"
            in list(resume("saved-run", str(store.directory)))[0][0]
        )
        assert (
            "already in progress"
            in list(web["process_with_live_logs"]("idea", "", "Method Design"))[0][0]
        )
        assert lock.locked()
    assert not web["LOG_DIR"].exists()


@pytest.mark.parametrize("outcome", ["success", "error", "budget"])
def test_resume_streams_logs_usage_and_restores_environment(
    web,
    saved_checkpoint,
    monkeypatch,
    outcome,
    caplog,
):
    store, request = saved_checkpoint
    monkeypatch.setattr(launcher, "ENV_FILE", web["ENV_FILE"])
    web["ENV_FILE"].write_text(
        "OPENAI_API_KEY=checkpoint-secret\nHARNESS_STAGES=idea\n"
    )
    monkeypatch.setenv("AGENT_HARNESS", "builtin")
    monkeypatch.setenv("CATEGORY", "current-category")
    if outcome == "budget":
        monkeypatch.setenv("MAX_TOKENS_BUDGET", "10")
    before = dict(os.environ)
    release = threading.Event()

    def wait_for_stream(_warning=None):
        assert release.wait(timeout=2)

    def run(question, reference, mode, log_path, saved_request):
        assert (question, reference, mode) == (
            None,
            "Saved reference",
            launcher.REFERENCE_IDEA_MODE,
        )
        assert saved_request == request
        assert os.environ["CATEGORY"] == "vq"
        assert os.environ["INSTANCE_ID"] == "saved-case"
        assert os.environ["AGENT_HARNESS"] == "codex"
        assert os.environ["HARNESS_MODEL"] == "saved-model"
        assert os.environ["EXECUTION_MODE"] == "local"
        assert os.environ["CHECKPOINT_DIR"] == str(store.directory)
        assert os.environ["CHECKPOINT_RUN_ID"] == "saved-run"
        assert os.environ["RESUME_RUN"] == "true"
        assert os.environ["OPENAI_API_KEY"] == "checkpoint-secret"
        tracker = get_active_tracker()
        log_path.write_text("[codex] plan started with checkpoint-secret.\n")
        tracker.record_response(
            {"usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10}},
            model="offline",
            cost_usd=0.002,
            log_warning=wait_for_stream,
        )
        wait_for_stream()
        if outcome == "error":
            raise RuntimeError("broken <step> checkpoint-secret")
        tracker.check_budget()
        return "Resumed successfully"

    monkeypatch.setattr(launcher, "_run_mode", run)
    updates = []
    for update in web["resume_checkpoint_with_live_logs"](
        "saved-run", str(store.directory)
    ):
        updates.append(update)
        if "Processing... | Prompt tokens: 7" in update[0]:
            release.set()
    assert any("Processing... | Prompt tokens: 7" in status for status, _ in updates)
    status, messages = updates[-1]
    assert "Prompt tokens: 7" in status and "$0.0020" in status
    assert "**[codex]** plan started with [redacted]." in messages[0]["content"]
    assert "checkpoint-secret" not in repr(updates) + caplog.text
    assert ("status-success" if outcome == "success" else "status-error") in status
    if outcome == "error":
        assert "broken &lt;step&gt;" in status
    if outcome == "budget":
        assert "100% used" in status
    assert dict(os.environ) == before
    assert not web["RUN_BUTTON_LOCK"].locked()
    assert not global_state.RUN_LOCK.locked()
    assert web["LOG_FILE"].is_file()


def test_paper_pdf_prefers_latest_and_rejects_escape_or_stale_fallback(
    web, monkeypatch, tmp_path
):
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(launcher, "ENV_FILE", web["ENV_FILE"])
    legacy = (
        tmp_path / "vq" / "target_sections" / "one_layer_vq" / "iclr2025_conference.pdf"
    )
    external = tmp_path / "research_agent" / "workplace_paper" / "paper" / "paper.pdf"
    for path in (legacy, external):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"%PDF-1.4\n")
    assert web["return_paper_file"]() == str(legacy)
    global_state.LAST_PAPER_PDF = str(external)
    assert web["return_paper_file"]() == str(external)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4\n")
    link = external.with_name("linked.pdf")
    link.symlink_to(outside)
    global_state.LAST_PAPER_PDF = str(link)
    with pytest.raises(web["gr"].Error, match="Paper PDF not found"):
        web["return_paper_file"]()

    global_state.LAST_PAPER_PDF = str(external)
    monkeypatch.setenv("MAX_TOKENS_BUDGET", "invalid")
    with pytest.raises(ValueError):
        launcher.main_ai_researcher("", "", launcher.PAPER_MODE)
    assert global_state.LAST_PAPER_PDF is None
    with pytest.raises(web["gr"].Error, match="Paper PDF not found"):
        web["return_paper_file"]()


def test_paper_log_formats_external_harness_events(web):
    path = web["_new_run_log"](launcher.PAPER_MODE)
    data = b"[codex] Drafting a paper.\nINFO: Wrote figures.\n"
    path.write_bytes(data)
    messages, offset = web["get_latest_logs"](
        [], 0, path=path, mode=launcher.PAPER_MODE
    )
    assert offset == len(data)
    assert messages == [
        {
            "role": "assistant",
            "content": "**[codex]** Drafting a paper.\n\nINFO: Wrote figures.",
        },
    ]


def test_configured_local_root_is_available_for_paper_downloads(
    web, monkeypatch, tmp_path
):
    monkeypatch.setattr(os, "environ", {})
    root = tmp_path / "local"
    root.mkdir()
    web["ENV_FILE"].write_text(f"LOCAL_ROOT={root}\n")
    allowed, blocked = web["file_access_paths"]()
    assert str(root) in allowed
    assert str(tmp_path / "research_agent" / "workplace_paper") in allowed
    assert blocked == [str(web["ENV_FILE"]), str(tmp_path / "paper_agent" / ".env")]

    paper = root / "generated.pdf"
    paper.write_bytes(b"%PDF-1.4\n")
    global_state.LAST_PAPER_PDF = str(paper)
    assert web["return_paper_file"]() == str(paper)
    web["ENV_FILE"].write_text("LOCAL_ROOT=/\n")
    assert "/" not in web["file_access_paths"]()[0]
    with pytest.raises(web["gr"].Error, match="Paper PDF not found"):
        web["return_paper_file"]()

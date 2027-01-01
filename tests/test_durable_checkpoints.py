import asyncio
import json
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest
from test_agent_resilience import agent_runtime as agent_runtime
from test_agent_resilience import offline_inno as offline_inno
from test_harness_orchestrator import CANARY
from test_harness_orchestrator import benchmark as benchmark
from test_harness_orchestrator import codex as codex
from test_harness_orchestrator import env as env
from test_harness_orchestrator import launch_environment as launch_environment
from test_harness_orchestrator import request_spec as request_spec

import main_ai_researcher as launcher
import research_agent
from research_agent import cli
from research_agent.checkpoints import (
    CheckpointError,
    CheckpointLockError,
    CheckpointMismatchError,
    CheckpointNotFoundError,
    CheckpointStore,
    RequestCheckpointJournal,
    compute_request_fingerprint,
    compute_run_fingerprint,
    get_active_journal,
    use_request_journal,
)
from research_agent.harness import (
    BuiltinHarness,
    HarnessConfig,
    HarnessTask,
    run_harness_workflow,
)
from research_agent.harness import orchestrator as workflow
from research_agent.token_budget import (
    BudgetConfig,
    BudgetExceededError,
    TokenBudgetTracker,
    use_tracker,
)

FINGERPRINT = compute_run_fingerprint({"mode": "plan", "stages": ["survey"]})


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_store_crud_wal_and_redaction(tmp_path, monkeypatch):
    monkeypatch.setenv("FIXTURE_TOKEN", CANARY)
    store = CheckpointStore(tmp_path / "private")
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    if os.name == "posix":
        assert store.path.stat().st_mode & 0o777 == 0o600
        assert store.directory.stat().st_mode & 0o777 == 0o700
    with pytest.raises(CheckpointNotFoundError):
        store.acquire_run("missing", FINGERPRINT, resume=True)
    assert not store.list_runs()

    with store.run_lease(
        "run",
        FINGERPRINT,
        workplace=tmp_path,
        request={"mode": "plan", "stages": ["survey", "plan"], "idea": CANARY},
    ) as token:
        journal = RequestCheckpointJournal(store, "run", token)
        journal.record_completion(
            "chat", FINGERPRINT, {"content": CANARY, CANARY: CANARY}
        )
        store.save_progress(
            "run",
            token,
            status="completed",
            usage={"total_tokens": 5},
            metadata={CANARY: {"token": CANARY}},
            stage={
                "stage": "survey",
                "status": "completed",
                "exit_code": 0,
                "output_text": CANARY,
                "session_id": "session",
                "skills_used": ["survey"],
            },
        )
        assert not store.clean_runs()
    stored = store.get_run("run")
    assert stored["owner_pid"] is None
    assert stored["last_session_id"] == "session"
    assert stored["request_count"] == 1
    assert stored["request"]["idea"] == "[redacted]"
    assert stored["stages"][0]["output_text"] == "[redacted]"
    assert stored["metadata"] == {"[redacted]": {"token": "[redacted]"}}

    with pytest.raises(CheckpointError, match="--resume or a fresh --run-id"):
        store.acquire_run("run", FINGERPRINT)
    with store.run_lease("run", FINGERPRINT, resume=True) as token:
        assert RequestCheckpointJournal(store, "run", token).next_replay(
            "chat", FINGERPRINT
        ) == {
            "content": "[redacted]",
            "[redacted]": "[redacted]",
        }
    with store.run_lease("failed", FINGERPRINT) as token:
        store.save_progress("failed", token, status="failed")
    failed, completed = store.list_runs()
    assert (failed["run_id"], completed["run_id"]) == ("failed", "run")
    assert completed["completed_stages"] == completed["recorded_stages"] == 1
    assert completed["total_stages"] == 2
    assert completed["usage"] == {"total_tokens": 5}
    assert all(
        CANARY.encode() not in path.read_bytes() for path in store.directory.iterdir()
    )
    assert store.clean_runs() == ["run"]
    with closing(sqlite3.connect(store.path)) as connection:
        for table in ("requests", "stages"):
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (
                0,
            )
    store.delete_run("failed")
    with store.run_lease("locked", FINGERPRINT):
        assert store.clean_runs(completed_only=False) == []
    assert store.clean_runs(completed_only=False) == ["locked"]


def test_run_lease_rejects_live_owner_and_releases_on_exception(tmp_path):
    store = CheckpointStore(tmp_path)
    other = CheckpointStore(tmp_path)
    with (
        pytest.raises(RuntimeError, match="interrupted"),
        store.run_lease("run", FINGERPRINT),
    ):
        with pytest.raises(CheckpointLockError):
            other.acquire_run("run", FINGERPRINT, resume=True)
        with pytest.raises(CheckpointLockError):
            other.delete_run("run")
        raise RuntimeError("interrupted")
    with other.run_lease("run", FINGERPRINT, resume=True) as token:
        store.release_run("run", "wrong token")
        assert store.get_run("run")["owner_pid"] == os.getpid()
        with pytest.raises(CheckpointLockError):
            store.save_progress("run", "wrong token", status="failed")
        other.save_progress("run", token, status="completed")
    assert store.get_run("run")["status"] == "completed"


def test_simultaneous_first_open_grants_one_lease(tmp_path):
    ready = Barrier(3)

    def acquire():
        ready.wait(timeout=5)
        store = CheckpointStore(tmp_path)
        try:
            return store.acquire_run("run", FINGERPRINT)
        except CheckpointLockError:
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        attempts = [pool.submit(acquire) for _ in range(3)]
        (token,) = [
            token for attempt in attempts if (token := attempt.result()) is not None
        ]
    CheckpointStore(tmp_path).release_run("run", token)


@pytest.mark.skipif(os.name != "posix", reason="POSIX process liveness check")
def test_reclaim_dead_owner(tmp_path, monkeypatch):
    store = CheckpointStore(tmp_path)
    old_token = store.acquire_run("run", FINGERPRINT)
    dead_pid = os.getpid() + 1
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("UPDATE runs SET owner_pid = ?", (dead_pid,))
    kill = Mock(return_value=None)
    monkeypatch.setattr(os, "kill", kill)
    with pytest.raises(CheckpointLockError):
        store.acquire_run("run", FINGERPRINT, resume=True)
    kill.assert_called_once_with(dead_pid, 0)
    kill.side_effect = ProcessLookupError
    token = store.acquire_run("run", FINGERPRINT, resume=True)
    assert token != old_token
    store.release_run("run", old_token)
    assert store.get_run("run")["owner_pid"] == os.getpid()
    store.release_run("run", token)


def test_fingerprint_is_canonical_and_store_allows_explicit_override(tmp_path):
    assert FINGERPRINT == compute_run_fingerprint(
        {"stages": ("survey",), "mode": "plan"}
    )
    store = CheckpointStore(tmp_path)
    with store.run_lease("run", FINGERPRINT):
        pass
    changed = compute_run_fingerprint({"mode": "idea", "stages": ["survey"]})
    with pytest.raises(CheckpointMismatchError):
        store.acquire_run("run", changed, resume=True)
    with store.run_lease("run", changed, resume=True, allow_mismatch=True):
        assert store.get_run("run")["fingerprint"] == FINGERPRINT


@pytest.fixture
def checkpoint_request(request_spec, tmp_path):
    return replace(
        request_spec, checkpoint_dir=tmp_path / "checkpoints", run_id="workflow"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"idea": "A changed hypothesis"},
        {"references": "A changed reference"},
        {"category": "other"},
        {"mode": "idea"},
        {"stages": ("survey",)},
    ],
)
def test_orchestrator_rejects_changed_inputs(checkpoint_request, env, change):
    request = checkpoint_request
    run_harness_workflow(request, env={**env, "FIXTURE_FAIL_STAGE": "plan"})
    with pytest.raises(CheckpointMismatchError):
        run_harness_workflow(replace(request, resume=True, **change), env=env)
    assert not (request.workplace_root / "call-implement.json").exists()


def test_external_resume_replays_stage_and_restores_session(checkpoint_request, env):
    request = checkpoint_request
    work = request.workplace_root
    assert not run_harness_workflow(
        request, env={**env, "FIXTURE_FAIL_STAGE": "plan"}
    ).ok
    store = CheckpointStore(request.checkpoint_dir)
    saved = store.get_run(request.run_id)
    assert [stage["status"] for stage in saved["stages"]] == ["completed", "failed"]
    assert saved["last_session_id"] == "session-survey"
    (work / "call-survey.json").unlink()
    (work / "stages" / "survey.md").unlink()
    result = run_harness_workflow(replace(request, resume=True), env=env)
    assert result.ok and result.metadata["resumed_stages"] == ["survey"]
    assert result.metadata["run_id"] == request.run_id
    assert result.metadata["checkpoint_dir"] == str(request.checkpoint_dir)
    assert [stage.stage for stage in result.stages] == [
        "survey",
        "plan",
        "implement",
        "analyze",
    ]
    assert not (work / "call-survey.json").exists()
    assert read_json(work / "call-plan.json")["args"] == [
        "exec",
        "resume",
        "session-survey",
    ]
    assert "survey output [redacted]" == (work / "stages" / "survey.md").read_text()
    assert "analyze output [redacted]" in (work / "research_summary.md").read_text()
    assert read_json(work / "run_manifest.json") == result.to_dict()
    assert store.get_run(request.run_id)["status"] == "completed"


def test_sqlite_commit_recovers_missing_markdown(checkpoint_request, env, monkeypatch):
    request = checkpoint_request
    atomic_write = workflow.atomic_write_text

    def interrupt(path, content):
        if path.name == "survey.md":
            raise OSError("interrupted before file replacement")
        atomic_write(path, content)

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "atomic_write_text", interrupt)
        with pytest.raises(OSError, match="interrupted before file replacement"):
            run_harness_workflow(request, env=env)
    saved = CheckpointStore(request.checkpoint_dir).get_run(request.run_id)
    assert saved["stages"][0]["status"] == "completed"
    assert saved["usage"]["total_tokens"] == 5
    assert not (request.workplace_root / "stages" / "survey.md").exists()
    result = run_harness_workflow(replace(request, resume=True), env=env)
    assert result.metadata["resumed_stages"] == ["survey"]
    assert result.usage_snapshot["total_tokens"] == 20


def test_external_budget_resume_preserves_spend(checkpoint_request, env):
    request = checkpoint_request
    env = {**env, "HARNESS_MODEL": "gpt-4o", "MAX_TOKENS_BUDGET": "10"}
    store = CheckpointStore(request.checkpoint_dir)
    with pytest.raises(BudgetExceededError):
        run_harness_workflow(request, env=env)
    saved = store.get_run(request.run_id)
    assert saved["status"] == "budget_exceeded"
    assert [stage["status"] for stage in saved["stages"]] == [
        "completed",
        "budget_exceeded",
    ]
    assert saved["stages"][0]["usage"]["total_tokens"] == 5
    assert saved["usage"]["total_tokens"] == 10
    assert saved["usage"]["total_cost_usd"] == pytest.approx(0.000055)
    assert (
        read_json(request.workplace_root / "run_manifest.json")["status"]
        == "budget_exceeded"
    )

    tracker = TokenBudgetTracker.from_env({**env, "MAX_TOKENS_BUDGET": "26"})
    with use_tracker(tracker):
        result = run_harness_workflow(replace(request, resume=True), env=env)
    assert result.ok and result.metadata["resumed_stages"] == ["survey"]
    assert tracker.total_tokens == 25
    assert tracker.total_cost_usd == pytest.approx(0.0001375)
    assert tracker.snapshot()["remaining_tokens"] == 1
    assert tracker.by_source["codex"]["calls"] == 5


@pytest.mark.parametrize(
    "response",
    [
        {},
        [],
        None,
        {"choices": []},
        {"choices": [{"delta": {"content": "chunk"}}]},
        {"choices": [{"message": {}}]},
        {"content": " "},
    ],
)
def test_journal_rejects_incomplete_responses(tmp_path, response):
    store = CheckpointStore(tmp_path)
    with store.run_lease("run", FINGERPRINT) as token:
        journal = RequestCheckpointJournal(store, "run", token)
        with pytest.raises(ValueError, match="completed chat response"):
            journal.record_completion("scope", FINGERPRINT, response)
        assert journal.next_replay("scope", FINGERPRINT) is None
    assert store.get_run("run")["request_count"] == 0


def test_journal_scopes_and_remaining_sequence(tmp_path):
    store = CheckpointStore(tmp_path)
    fingerprint = compute_request_fingerprint(
        "model", [{"role": "user", "content": "first"}]
    )
    with store.run_lease("run", FINGERPRINT) as token:
        journal = RequestCheckpointJournal(store, "run", token, stage="plan")
        journal.record_completion(
            "chat",
            fingerprint,
            {
                "choices": [
                    {
                        "message": {
                            "tool_calls": [
                                {
                                    "id": "call",
                                    "function": {"name": "test", "arguments": "{}"},
                                }
                            ],
                        }
                    }
                ]
            },
        )
    with store.run_lease("run", FINGERPRINT, resume=True) as token:
        survey = RequestCheckpointJournal(store, "run", token, stage="survey")
        assert survey.next_replay("chat", fingerprint) is None
        survey.ensure_replayed()
        plan = RequestCheckpointJournal(store, "run", token, stage="plan")
        with pytest.raises(CheckpointMismatchError, match="skipped"):
            plan.ensure_replayed()
        assert plan.next_replay("chat", fingerprint)["choices"]
        plan.ensure_replayed()


def _response(text):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=SimpleNamespace(role="assistant", content=text))
        ],
        model="gpt-4o",
        usage=SimpleNamespace(
            prompt_tokens=3, completion_tokens=2, total_tokens=5, cost=0.125
        ),
    )


@pytest.fixture
def fake_completion(monkeypatch):
    client = ModuleType("litellm")
    client.completion = Mock(
        side_effect=[_response("first answer"), _response("second answer")]
    )
    monkeypatch.setitem(sys.modules, "litellm", client)
    return client.completion


def test_builtin_replays_budget_limited_response_without_counting_twice(
    tmp_path, fake_completion
):
    store = CheckpointStore(tmp_path)
    adapter = BuiltinHarness(HarnessConfig(model="gpt-4o"))
    task = HarnessTask(prompt="first")
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=5, log_each_call=False))
    with store.run_lease("run", FINGERPRINT) as token, use_tracker(tracker):
        journal = RequestCheckpointJournal(store, "run", token)
        with use_request_journal(journal), pytest.raises(BudgetExceededError):
            adapter.run_task(task)

    saved = store.get_run("run")
    assert saved["request_count"] == 1
    assert saved["usage"]["total_tokens"] == 5
    assert saved["usage"]["total_cost_usd"] == 0.125
    fake_completion.assert_called_once()

    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=11, log_each_call=False))
    tracker.seed_from_snapshot(saved["usage"])
    with (
        store.run_lease("run", FINGERPRINT, resume=True) as token,
        use_tracker(tracker),
    ):
        journal = RequestCheckpointJournal(store, "run", token)
        with use_request_journal(journal):
            with pytest.raises(CheckpointMismatchError):
                adapter.run_task(HarnessTask(prompt="changed"))
            fake_completion.assert_called_once()
            replay = adapter.run_task(task)
            assert replay.output_text == "first answer"
            assert replay.usage.cost_usd == 0.125
            assert tracker.calls == 1
            fresh = adapter.run_task(HarnessTask(prompt="second"))
        assert get_active_journal() is None
        journal.ensure_replayed()
    assert fresh.output_text == "second answer"
    assert fake_completion.call_count == 2
    assert tracker.total_tokens == 10
    assert tracker.total_cost_usd == 0.25


@pytest.mark.parametrize("asynchronous", [False, True])
def test_metachain_sync_and_async_request_replay(agent_runtime, tmp_path, asynchronous):
    core = agent_runtime
    client = core.MetaChain()
    store = CheckpointStore(tmp_path)
    agent = SimpleNamespace(
        name="fixture-agent",
        model="gpt-4o",
        instructions="Help with research",
        examples=None,
        functions=[],
        tool_choice=None,
    )
    completion = core.acompletion if asynchronous else core.completion
    completion.side_effect = [_response("first answer"), _response("second answer")]

    def call(prompt, model=None):
        method = (
            client.get_chat_completion_async
            if asynchronous
            else client.get_chat_completion
        )
        result = method(
            agent, [{"role": "user", "content": prompt}], {}, model, False, False
        )
        return asyncio.run(result) if asynchronous else result

    tracker = TokenBudgetTracker()
    with store.run_lease("run", FINGERPRINT) as token, use_tracker(tracker):
        with use_request_journal(RequestCheckpointJournal(store, "run", token)):
            call("first")
    assert store.get_run("run")["request_count"] == 1
    completion.assert_called_once()

    tracker = TokenBudgetTracker()
    tracker.seed_from_snapshot(store.get_run("run")["usage"])
    with (
        store.run_lease("run", FINGERPRINT, resume=True) as token,
        use_tracker(tracker),
    ):
        with use_request_journal(RequestCheckpointJournal(store, "run", token)):
            with pytest.raises(CheckpointMismatchError):
                call("first", model="gpt-4o-mini")
            with pytest.raises(CheckpointMismatchError):
                call("changed")
            assert call("first")["choices"][0]["message"]["content"] == "first answer"
            completion.assert_called_once()
            assert tracker.total_tokens == 5
            call("second")
    assert completion.call_count == 2
    assert tracker.total_tokens == 10
    assert store.get_run("run")["request_count"] == 2


def test_metachain_emulated_tool_replay_preserves_history(
    agent_runtime, tmp_path, monkeypatch
):
    core = agent_runtime
    client = core.MetaChain()
    store = CheckpointStore(tmp_path)
    agent = SimpleNamespace(
        name="fixture-agent",
        model="gpt-4o",
        instructions="Help with research",
        examples=None,
        functions=[],
        tool_choice="required",
    )
    monkeypatch.setattr(core, "NOT_USE_FN_CALL", ("gpt-4o",))
    monkeypatch.setattr(core, "convert_tools_to_description", lambda tools: "")
    converted = {"role": "assistant", "content": "normalized", "tool_calls": []}
    monkeypatch.setattr(
        core,
        "convert_non_fncall_messages_to_fncall_messages",
        lambda *args: [converted],
    )
    core.acompletion.return_value = _response("first answer")

    def call():
        result = asyncio.run(
            client.get_chat_completion_async(
                agent,
                [{"role": "user", "content": "original prompt"}],
                {},
                None,
                False,
                False,
            )
        )
        message = core.response_field(core.first_completion_choice(result), "message")
        return core._history_message(message, agent.name)

    with store.run_lease("run", FINGERPRINT) as token:
        with use_request_journal(RequestCheckpointJournal(store, "run", token)):
            initial = call()
    with store.run_lease("run", FINGERPRINT, resume=True) as token:
        with use_request_journal(RequestCheckpointJournal(store, "run", token)):
            assert call() == initial
    core.acompletion.assert_awaited_once()


def test_cli_checkpoint_resume_and_management(
    launch_environment, tmp_path, capsys, monkeypatch
):
    directory = tmp_path / "checkpoints"
    flags = ["--checkpoint-dir", str(directory)]
    monkeypatch.setenv("FIXTURE_FAIL_STAGE", "plan")
    assert cli.cli(["run", "--harness", "codex", "--run-id", "test-run", *flags]) == 1
    assert CANARY not in capsys.readouterr().err

    assert (
        cli.cli(
            [
                "run",
                "--harness",
                "codex",
                "--run-id",
                "test-run",
                "--resume",
                "--dry-run",
                "--json",
                *flags,
            ]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert (plan["checkpoint_dir"], plan["run_id"], plan["resume"]) == (
        str(directory),
        "test-run",
        True,
    )
    assert plan["next_stage"] == "plan"
    work = Path(plan["workplace"])

    assert cli.cli(["checkpoints", "list", "--json", *flags]) == 0
    (run,) = json.loads(capsys.readouterr().out)
    assert (run["run_id"], run["completed_stages"]) == ("test-run", 1)

    assert cli.cli(["checkpoints", "show", "test-run", "--json", *flags]) == 0
    output = capsys.readouterr().out
    assert CANARY not in output
    assert json.loads(output)["status"] == "failed"

    assert cli.cli(["checkpoints", "clean", "--json", *flags]) == 0
    assert json.loads(capsys.readouterr().out) == []

    monkeypatch.setenv("CHECKPOINT_DIR", str(directory))
    assert cli.cli(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["checkpoints"]["database_exists"]
    assert (
        cli.cli(
            ["resume", "test-run", "--dry-run", "--json", "--max-tokens-budget", "50"]
        )
        == 0
    )
    plan = json.loads(capsys.readouterr().out)
    assert (plan["next_stage"], plan["harness"], plan["instance_id"]) == (
        "plan",
        "codex",
        "case",
    )
    assert plan["budget"]["max_tokens_budget"] == 50
    assert plan["workplace"] == str(work)

    (work / "call-survey.json").unlink()
    monkeypatch.delenv("FIXTURE_FAIL_STAGE")
    report = tmp_path / "usage.json"
    log = tmp_path / "resumed.log"
    assert (
        cli.cli(
            [
                "resume",
                "test-run",
                "--max-tokens-budget",
                "50",
                "--max-cost-usd",
                "2",
                "--usage-report",
                str(report),
                "--log-path",
                str(log),
            ]
        )
        == 0
    )
    assert "analyze output [redacted]" in capsys.readouterr().out
    assert not (work / "call-survey.json").exists()
    assert read_json(work / "run_manifest.json")["metadata"]["resumed_stages"] == [
        "survey"
    ]
    assert read_json(report)["total_tokens"] == 20
    assert "plan started" in log.read_text()

    assert cli.cli(["checkpoints", "delete", "test-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "run_id": "test-run",
        "deleted": True,
    }
    assert cli.cli(["checkpoints", "show", "test-run", "--json"]) == 2
    assert "does not exist" in capsys.readouterr().err


def test_cli_validates_checkpoint_flags(launch_environment, tmp_path, capsys):
    flags = ["--checkpoint-dir", str(tmp_path / "checkpoints")]
    for options, error in (
        (["--resume", *flags], "requires --run-id"),
        (["--run-id", "bad/id", *flags], "simple name"),
        (["--run-id", "test-run"], "CHECKPOINT_DIR"),
        (["--resume", "--run-id", "missing", *flags], "No checkpoint database"),
    ):
        assert cli.cli(["run", "--dry-run", "--json", *options]) == 2
        assert error in capsys.readouterr().err
    assert not (tmp_path / "checkpoints").exists()


def test_builtin_launcher_binds_journal_and_resumes_original_workplace(
    launch_environment,
    tmp_path,
    fake_completion,
    capsys,
    monkeypatch,
):
    directory = tmp_path / "checkpoints"
    monkeypatch.setenv("CHECKPOINT_DIR", str(directory))
    monkeypatch.setenv("CHECKPOINT_RUN_ID", "builtin-run")
    monkeypatch.setenv("AGENT_HARNESS", "builtin")
    monkeypatch.setenv("EXECUTION_MODE", "local")
    calls = []
    adapter = BuiltinHarness(HarnessConfig(model="gpt-4o"))

    def builtin(args, idea, references):
        assert get_active_journal() is not None
        calls.append((args.checkpoint_workplace, idea, references))
        assert (
            adapter.run_task(HarnessTask(prompt="first")).output_text == "first answer"
        )
        if len(calls) == 1:
            raise RuntimeError("interrupted after first request")
        return adapter.run_task(HarnessTask(prompt="second")).output_text

    monkeypatch.setattr(
        research_agent,
        "run_infer_plan",
        SimpleNamespace(main=builtin),
        raising=False,
    )
    assert (
        cli.cli(["run", "--idea", "Custom idea", "--references", "Custom paper"]) == 1
    )
    assert "interrupted after first request" in capsys.readouterr().err
    store = CheckpointStore(directory)
    assert store.get_run("builtin-run")["status"] == "failed"
    assert store.get_run("builtin-run")["request_count"] == 1

    assert cli.cli(["resume", "builtin-run"]) == 0
    assert "second answer" in capsys.readouterr().out
    assert calls == [calls[0], calls[0]]
    assert calls[0][1:] == ("Custom idea", "Custom paper")
    assert calls[0][0] == store.get_run("builtin-run")["workplace"]
    assert fake_completion.call_count == 2
    saved = store.get_run("builtin-run")
    assert saved["status"] == "completed"
    assert saved["usage"]["total_tokens"] == 10
    assert saved["request_count"] == 2
    assert get_active_journal() is None
    assert not launcher.global_state.RUN_LOCK.locked()

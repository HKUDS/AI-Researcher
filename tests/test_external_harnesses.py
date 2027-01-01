import json
import os
import stat
import sys
import textwrap
import tomllib
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import quote

import pytest

from research_agent import cli
from research_agent.harness import (
    ClaudeCodeHarness,
    CodexCliHarness,
    HarnessConfig,
    HarnessTask,
    HarnessUnavailableError,
    HarnessUsage,
    OpenHarnessAdapter,
    PiAgentHarness,
    cli_base,
    create_harness,
    list_harnesses,
    summarize_harness_config,
)
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    use_tracker,
)

ADAPTERS = (ClaudeCodeHarness, CodexCliHarness, PiAgentHarness, OpenHarnessAdapter)
NAMES = ["builtin", *(adapter.name for adapter in ADAPTERS)]


@pytest.fixture
def fake_cli(tmp_path):
    if os.name != "posix":
        pytest.skip("Fake executables use POSIX shebangs.")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    def make(name, script):
        path = bin_dir / name
        path.write_text(
            f"#!{sys.executable}\n" + textwrap.dedent(script), encoding="utf-8"
        )
        path.chmod(0o700)
        return path

    return make


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda cls: cls.name)
def test_command_and_prompt(adapter, fake_cli, tmp_path):
    binary = fake_cli(
        adapter.binary_candidates[0],
        """
        import json
        import os
        import stat
        import sys
        from pathlib import Path

        args = sys.argv[1:]
        record = {
            "args": args, "stdin": sys.stdin.read(), "cwd": str(Path.cwd()),
            "harness": os.environ["AI_RESEARCHER_HARNESS"],
            "stage": os.environ["AI_RESEARCHER_STAGE"],
            "overlay": os.environ["FIXTURE_OVERLAY"],
        }
        if "--mcp-config" in args:
            config = Path(args[args.index("--mcp-config") + 1])
            record["config"] = json.loads(config.read_text())
            record["mode"] = stat.S_IMODE(config.stat().st_mode)
            record["path"] = str(config)
        Path("command.json").write_text(json.dumps(record))
    """,
    )
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("  Review sources.\n", encoding="utf-8")
    markdown = tmp_path / "extra.markdown"
    markdown.write_text("Cite evidence.", encoding="utf-8")
    malformed = tmp_path / "invalid.md"
    malformed.write_bytes(b"\xff")
    ignored = tmp_path / "ignored.txt"
    ignored.write_text("Ignore this file.", encoding="utf-8")
    servers = {
        "local-tools": {
            "command": "example",
            "args": [tmp_path / "script.py", "two words"],
            "env": {"QUOTED": 'one "two"\n三'},
            "enabled": True,
        }
    }
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = HarnessConfig(
        binary=str(binary),
        workplace=workspace,
        model="example-model",
        provider="example-provider",
        max_turns=3,
        skill_paths=(skill_dir, markdown, tmp_path / "missing.md", malformed, ignored),
        mcp_servers=servers,
        extra_args=("--extra", "two words"),
        env_overrides={"FIXTURE_OVERLAY": "applied", "AI_RESEARCHER_STAGE": "ignored"},
    )
    task = HarnessTask(
        "Study",
        stage="survey",
        system_prompt="Check facts.",
        resume_session_id="resume-me",
    )
    harness = adapter(config)
    result = harness.run_task(task)
    assert result.ok
    assert result.session_id == "resume-me"
    record = json.loads((workspace / "command.json").read_text())
    assert (record["cwd"], record["harness"], record["stage"], record["overlay"]) == (
        str(workspace),
        adapter.name,
        "survey",
        "applied",
    )
    assert task.system_prompt == "Check facts."
    assert task.prompt == "Study"
    composed = "Check facts.\n\nReview sources.\n\nCite evidence."
    config_path = record.get("path")
    expected_servers = config.to_dict()["mcp_servers"]
    if adapter is ClaudeCodeHarness:
        assert record["args"] == [
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "example-model",
            "--max-turns",
            "3",
            "--append-system-prompt",
            composed,
            "--mcp-config",
            config_path,
            "--resume",
            "resume-me",
            "--extra",
            "two words",
        ]
        assert record["stdin"] == "Study"
    elif adapter is CodexCliHarness:
        args = record["args"]
        assert args[:10] == [
            "exec",
            "resume",
            "resume-me",
            "--json",
            "--skip-git-repo-check",
            "-m",
            "example-model",
            "-c",
            'approvals_reviewer="auto_review"',
            "-c",
        ]
        assert tomllib.loads(args[10]) == {"mcp_servers": expected_servers}
        assert args[11:] == ["--extra", "two words", "-"]
        assert record["stdin"] == composed + "\n\nStudy"
        fresh_argv, _ = harness.build_command(
            HarnessTask("Study"),
            binary=str(binary),
            working_dir=workspace,
            mcp_config_path=None,
        )
        assert fresh_argv[1:12] == [
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-m",
            "example-model",
            "-C",
            str(workspace),
            "-s",
            "workspace-write",
            "-c",
            'approvals_reviewer="auto_review"',
        ]
    elif adapter is PiAgentHarness:
        assert record["args"] == [
            "--mode",
            "json",
            "-p",
            "--model",
            "example-model",
            "--provider",
            "example-provider",
            "--session",
            "resume-me",
            "--skill",
            str(skill_dir),
            "--skill",
            str(markdown),
            "--skill",
            str(malformed),
            "--skill",
            str(ignored),
            "--extra",
            "two words",
        ]
        assert record["stdin"] == "Check facts.\n\nStudy"
    else:
        assert record["args"] == [
            "run",
            "--output-format",
            "stream-json",
            "--model",
            "example-model",
            "--cwd",
            str(workspace),
            "--max-turns",
            "3",
            "--mcp-config",
            config_path,
            "--resume",
            "resume-me",
            "--extra",
            "two words",
        ]
        assert record["stdin"] == composed + "\n\nStudy"
    if config_path is not None:
        assert record["config"] == {"mcpServers": expected_servers}
        assert record["mode"] == stat.S_IRUSR | stat.S_IWUSR
        assert not Path(config_path).exists()
    else:
        assert adapter in (CodexCliHarness, PiAgentHarness)


CLAUDE_STREAM = [
    {"type": "system", "session_id": "session-id", "model": "example-model"},
    {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "name": "read"}]},
    },
    {
        "type": "user",
        "message": {"content": [{"type": "tool_result", "content": "found"}]},
    },
    {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "Evidence"}]},
    },
    {
        "type": "result",
        "result": "Evidence",
        "session_id": "session-id",
        "total_cost_usd": 0.02,
        "usage": {"input_tokens": 5, "output_tokens": 2, "cache_read_input_tokens": 3},
    },
]
CODEX_STREAM = [
    {"type": "thread.started", "thread_id": "session-id"},
    {"type": "item.started", "item": {"type": "command_execution", "command": "read"}},
    {
        "type": "item.completed",
        "item": {"type": "command_execution", "aggregated_output": "found"},
    },
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Evidence"}},
    {
        "type": "turn.completed",
        "usage": {"input_tokens": 8, "cached_input_tokens": 3, "output_tokens": 2},
    },
]
PI_USAGE = {
    "input": 5,
    "output": 2,
    "cacheRead": 3,
    "cacheWrite": 0,
    "totalTokens": 10,
    "cost": {"total": 0.02},
}
PI_STREAM = [
    {"type": "session", "id": "session-id"},
    {"type": "tool_execution_start", "toolName": "read"},
    {"type": "tool_execution_end", "toolName": "read", "result": "found"},
    {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": "Evi"},
    },
    {"type": "text_delta", "delta": "dence"},
    {
        "type": "turn_end",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "Evidence"}],
            "usage": PI_USAGE,
        },
    },
    {"type": "agent_end", "messages": [{"role": "assistant", "usage": PI_USAGE}]},
]
OPEN_STREAM = [
    {"type": "session", "session_id": "session-id"},
    {"type": "tool_call", "name": "read"},
    {"type": "tool_result", "content": "found"},
    {"type": "assistant", "text": "Evidence"},
    {
        "type": "usage",
        "prompt_tokens": 8,
        "completion_tokens": 2,
        "cached_prompt_tokens": 3,
        "cost_usd": 0.02,
    },
    {"type": "result", "output_text": "Evidence"},
]


@pytest.mark.parametrize(
    "adapter,stream,cost",
    [
        (ClaudeCodeHarness, CLAUDE_STREAM, 0.02),
        (CodexCliHarness, CODEX_STREAM, None),
        (PiAgentHarness, PI_STREAM, 0.02),
        (OpenHarnessAdapter, OPEN_STREAM, 0.02),
    ],
)
def test_live_events_usage_and_artifacts(adapter, stream, cost, fake_cli, tmp_path):
    binary = fake_cli(
        adapter.binary_candidates[0],
        f"""
        import json
        import sys
        import time
        from pathlib import Path

        sys.stdin.read()
        events = {stream!r}
        for event in events[:2]:
            print(json.dumps(event), flush=True)
        deadline = time.monotonic() + 3
        while not Path("callback-seen").is_file():
            if time.monotonic() > deadline:
                sys.exit("tool_call callback was not delivered live")
            time.sleep(0.005)
        for event in events[2:]:
            print(json.dumps(event), flush=True)
        Path("reports").mkdir()
        Path("reports/evidence.md").write_text("evidence")
    """,
    )
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "outside.md"
    outside.touch()
    (work / "escape.md").symlink_to(outside)
    seen = []

    def on_event(event):
        seen.append(event)
        if event.kind == "tool_call":
            (work / "callback-seen").touch()

    config = HarnessConfig(binary=str(binary), model="example-model", timeout_seconds=4)
    task = HarnessTask(
        "Study",
        working_dir=work,
        expected_artifacts=(
            "reports/*.md",
            "reports/evidence.md",
            "../outside.md",
            str(outside),
            "escape.md",
            "missing.md",
            "reports",
        ),
    )
    result = adapter(config).run_task(task, on_event=on_event)
    assert result.ok, result.metadata
    assert result.session_id == "session-id"
    assert result.output_text == "Evidence"
    assert result.usage == HarnessUsage(8, 2, 10, 3, cost, "example-model")
    assert result.artifacts == ["reports/evidence.md"]
    assert result.duration_seconds > 0
    assert result.events == seen
    assert [event.kind for event in seen] == [
        "start",
        "tool_call",
        "tool_result",
        *["text"] * (2 if adapter is PiAgentHarness else 1),
        "usage",
        "complete",
    ]
    assert (
        "".join(event.content for event in seen if event.kind == "text") == "Evidence"
    )
    assert seen[-2].data == result.usage.to_dict()


@pytest.mark.parametrize("adapter", ADAPTERS, ids=lambda cls: cls.name)
def test_plain_text_fallback(adapter, fake_cli, tmp_path):
    binary = fake_cli(
        "plain",
        """
        import sys
        sys.stdin.read()
        print("Plain text")
        print("Last line", end="")
    """,
    )
    harness = adapter(HarnessConfig(binary=str(binary), workplace=tmp_path))
    result = harness.run_task(HarnessTask("Study"))
    assert result.ok and result.output_text == "Plain text\nLast line"
    assert [event.kind for event in result.events] == [
        "start",
        "text",
        "text",
        "complete",
    ]


def test_large_stdin_and_stderr_are_drained_concurrently(fake_cli, tmp_path):
    binary = fake_cli(
        "noisy",
        """
        import sys
        sys.stderr.write("w" * 262144)
        print(len(sys.stdin.read()))
    """,
    )
    result = CodexCliHarness(
        HarnessConfig(binary=str(binary), workplace=tmp_path)
    ).run_task(HarnessTask("x" * 262144, timeout_seconds=3))
    assert result.ok and result.output_text == "262144"
    assert len(result.metadata["stderr"]) == 262144


@pytest.mark.parametrize("exit_code", [0, 7])
def test_parser_error_and_stderr_redaction(exit_code, fake_cli, tmp_path, monkeypatch):
    secret = "diagnostics canary/symbols"
    mcp_secret = "mcp-header-canary"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    binary = fake_cli(
        "error",
        f"""
        import json
        import os
        import sys
        from urllib.parse import quote

        value = os.environ["OPENAI_API_KEY"]
        print("partial answer", flush=True)
        print(json.dumps({{"type": "turn.failed", "error": {{"message": "failed " + value}}}}))
        print("diagnostics " + quote(value, safe=""), os.environ["FIXTURE_VALUE"], file=sys.stderr)
        sys.exit({exit_code})
    """,
    )
    harness = CodexCliHarness(
        HarnessConfig(
            binary=str(binary),
            workplace=tmp_path,
            env_overrides={"FIXTURE_VALUE": mcp_secret},
            mcp_servers={
                "fixture": {"headers": {"Authorization": "Bearer " + mcp_secret}}
            },
        )
    )
    events = []
    result = harness.run_task(HarnessTask("Study"), on_event=events.append)
    assert result.status == "failed" and result.exit_code == exit_code
    assert result.output_text == "partial answer"
    assert result.metadata == {
        "error": "failed [redacted]",
        "stderr": "diagnostics [redacted] [redacted]",
    }
    assert events[-1].kind == "error" and events[-1].content == "failed [redacted]"
    assert all(
        value not in json.dumps(result.to_dict())
        for value in (secret, quote(secret, safe=""), mcp_secret)
    )


def test_mcp_config_removed_on_failure_and_callback_exception(fake_cli, tmp_path):
    binary = fake_cli(
        "claude",
        """
        import sys
        from pathlib import Path
        args = sys.argv[1:]
        Path("mcp-path").write_text(args[args.index("--mcp-config") + 1])
        print("partial", flush=True)
        print("failure details", file=sys.stderr)
        sys.exit(7)
    """,
    )
    harness = ClaudeCodeHarness(
        HarnessConfig(
            binary=str(binary),
            workplace=tmp_path,
            mcp_servers={"fixture": {"command": "example"}},
        )
    )
    task = HarnessTask("Study", timeout_seconds=2)
    result = harness.run_task(task)
    assert result.status == "failed" and result.exit_code == 7
    assert result.metadata["error"] == "failure details"
    path_file = tmp_path / "mcp-path"
    assert not Path(path_file.read_text()).exists()

    def fail_on_text(event):
        if event.kind == "text":
            raise RuntimeError("callback failed")

    with pytest.raises(RuntimeError, match="callback failed"):
        harness.run_task(task, on_event=fail_on_text)
    assert not Path(path_file.read_text()).exists()


def test_timeout_kills_group_after_leader_exits(fake_cli, tmp_path):
    import fcntl

    child = """
import fcntl
import time
with open("child.lock", "w") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print("partial progress", flush=True)
    time.sleep(5)
"""
    binary = fake_cli(
        "sleeper",
        f"""
        import subprocess
        import sys
        subprocess.Popen([sys.executable, "-c", {child!r}])
    """,
    )
    result = PiAgentHarness(
        HarnessConfig(
            binary=str(binary),
            workplace=tmp_path,
            timeout_seconds=4,
        )
    ).run_task(HarnessTask("Study", timeout_seconds=0.3))
    assert result.status == "timeout" and result.exit_code == 124
    assert result.output_text == "partial progress"
    assert result.events[-1].kind == "error"
    assert "0.3 seconds" in result.metadata["error"]
    with (tmp_path / "child.lock").open("r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_config_timeout_with_closed_output_pipes(fake_cli, tmp_path):
    binary = fake_cli(
        "sleeper",
        """
        import os
        import time
        os.close(1)
        os.close(2)
        time.sleep(5)
    """,
    )
    result = CodexCliHarness(
        HarnessConfig(
            binary=str(binary),
            workplace=tmp_path,
            timeout_seconds=0.3,
        )
    ).run_task(HarnessTask("Study"))
    assert result.status == "timeout" and result.exit_code == 124
    assert result.duration_seconds < 2


@pytest.mark.parametrize(
    "limits,limit_type",
    [
        ({}, None),
        ({"MAX_TOKENS_BUDGET": "9"}, "tokens"),
        ({"MAX_COST_USD": "0.01"}, "cost_usd"),
    ],
)
def test_tracker_records_usage_and_enforces_budgets(
    limits, limit_type, fake_cli, tmp_path, monkeypatch
):
    binary = fake_cli(
        "claude",
        f"""
        import json
        import sys
        sys.stdin.read()
        print(json.dumps({CLAUDE_STREAM[-1]!r}))
    """,
    )
    tracker = TokenBudgetTracker.from_env({"TOKEN_USAGE_LOG": "false", **limits})
    harness = ClaudeCodeHarness(HarnessConfig(binary=str(binary), workplace=tmp_path))
    task = HarnessTask("Study")
    seen = []
    with use_tracker(tracker):
        if limit_type is None:
            result = harness.run_task(task)
            assert result.usage == HarnessUsage(8, 2, 10, 3, 0.02)
        else:
            with pytest.raises(BudgetExceededError) as breached:
                harness.run_task(task, on_event=seen.append)
            assert breached.value.limit_type == limit_type
            assert [event.kind for event in seen] == ["start", "text", "usage", "error"]

            spawn = Mock(side_effect=AssertionError("budget must block subprocess"))
            monkeypatch.setattr(cli_base.subprocess, "Popen", spawn)
            seen.clear()
            with pytest.raises(BudgetExceededError):
                harness.run_task(task, on_event=seen.append)
            spawn.assert_not_called()
            assert [event.kind for event in seen] == ["start", "error"]
    assert tracker.calls == 1 and tracker.total_tokens == 10
    assert tracker.cached_prompt_tokens == 3 and tracker.total_cost_usd == 0.02
    assert tracker.records[0].source == "claude-code"


def test_pi_and_codex_accumulate_turn_usage(fake_cli, tmp_path):
    for adapter, stream in (
        (PiAgentHarness, PI_STREAM),
        (CodexCliHarness, CODEX_STREAM),
    ):
        turn = stream[5] if adapter is PiAgentHarness else stream[-1]
        binary = fake_cli(
            adapter.name,
            f"""
            import json
            import sys
            sys.stdin.read()
            for event in {[turn, turn]!r}:
                print(json.dumps(event))
        """,
        )
        result = adapter(
            HarnessConfig(binary=str(binary), workplace=tmp_path)
        ).run_task(HarnessTask("Study"))
        assert result.ok and result.usage.total_tokens == 20
        assert (
            result.usage.prompt_tokens == 16 and result.usage.cached_prompt_tokens == 6
        )
        assert [
            event.data["total_tokens"]
            for event in result.events
            if event.kind == "usage"
        ] == [10, 20]


def test_tracker_estimates_cost_when_cli_reports_only_tokens(fake_cli, tmp_path):
    binary = fake_cli(
        "codex",
        f"""
        import json
        import sys
        sys.stdin.read()
        print(json.dumps({CODEX_STREAM[-1]!r}))
        """,
    )
    tracker = TokenBudgetTracker.from_env(
        {"MAX_COST_USD": "0.00001", "TOKEN_USAGE_LOG": "false"}
    )
    harness = CodexCliHarness(
        HarnessConfig(binary=str(binary), workplace=tmp_path, model="gpt-4o")
    )
    with use_tracker(tracker), pytest.raises(BudgetExceededError, match="Cost budget"):
        harness.run_task(HarnessTask("Study"))
    record = tracker.records[0]
    assert record.cost_estimated and record.cost_usd == pytest.approx(0.00003625)


def test_registry_auto_priority_and_missing_binary(fake_cli, tmp_path):
    bin_dir = tmp_path / "bin"
    env = {"PATH": str(bin_dir), "AGENT_HARNESS": "auto"}
    assert create_harness(env=env).name == "builtin"
    assert summarize_harness_config(env)["available_harnesses"] == ["builtin"]
    with pytest.raises(HarnessUnavailableError, match="Install Pi Coding Agent"):
        create_harness("pi", env=env)
    fake_cli("codex", "pass")
    assert isinstance(create_harness(env=env), CodexCliHarness)
    fake_cli("claude", "pass")
    assert isinstance(create_harness(env=env), ClaudeCodeHarness)
    fake_cli("pi-coding-agent", "pass")
    assert create_harness("pi", env=env).is_available(env) == (
        True,
        "CLI binary 'pi-coding-agent' ready",
    )
    summary = summarize_harness_config(env)
    assert summary["effective_harness"] == "claude-code"
    assert summary["available_harnesses"] == ["builtin", "claude-code", "codex", "pi"]
    assert summary["registered_harnesses"] == NAMES


def test_binary_overrides_are_scoped_and_relative_paths_survive_cwd(
    fake_cli, tmp_path, monkeypatch
):
    codex = fake_cli("codex", "print('found')")
    custom = fake_cli("custom", "pass")
    monkeypatch.chdir(tmp_path)
    empty_path = {"PATH": ""}
    assert CodexCliHarness(HarnessConfig(binary="bin/codex")).resolve_binary(
        empty_path
    ) == str(codex)
    assert CodexCliHarness(HarnessConfig(binary="custom")).resolve_binary(
        {"PATH": "bin"}
    ) == str(custom)
    harness = CodexCliHarness(
        HarnessConfig(binary="missing", env_overrides={"PATH": "bin"})
    )
    work = tmp_path / "workspace"
    work.mkdir()
    assert (
        harness.run_task(HarnessTask("Study", working_dir=work)).output_text == "found"
    )
    env = {**empty_path, "AGENT_HARNESS": "codex", "HARNESS_BIN": str(custom)}
    assert [row["name"] for row in list_harnesses(env) if row["available"]] == [
        "builtin",
        "codex",
    ]
    auto = {**env, "AGENT_HARNESS": "auto", "HARNESS_BIN": str(codex)}
    assert summarize_harness_config(auto)["effective_harness"] == "codex"
    assert create_harness(env=auto).name == "codex"


def test_cli_lists_registered_adapters_and_validates_workflow(
    fake_cli, tmp_path, monkeypatch, capsys
):
    fake_cli("codex", "raise AssertionError('The CLI must not run during diagnostics')")
    secret = "report-canary/with symbols"
    monkeypatch.setattr(cli, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        os,
        "environ",
        {
            "PATH": str(tmp_path / "bin"),
            "LLM_PROVIDER": "openai",
            "OPENAI_API_KEY": secret,
            "HARNESS_MODEL": quote(secret, safe=""),
            "AGENT_HARNESS": "auto",
            "EXECUTION_MODE": "local",
        },
    )
    assert cli.cli(["harness", "list", "--json"]) == 0
    listing = capsys.readouterr().out
    assert [row["name"] for row in json.loads(listing)["registered_harnesses"]] == NAMES
    assert cli.cli(["doctor", "--json"]) == 0
    doctor = capsys.readouterr().out
    summary = json.loads(doctor)["harness"]
    assert summary["effective_harness"] == "codex"
    assert summary["registered_harnesses"] == NAMES
    assert summary["model_override"] == "[redacted]"
    assert str(tmp_path) not in listing
    assert (
        secret not in listing + doctor
        and quote(secret, safe="") not in listing + doctor
    )

    instance = tmp_path / "benchmark" / "final" / "vq" / "one_layer_vq.json"
    instance.parent.mkdir(parents=True)
    instance.write_text('{"task1": "Study", "source_papers": ["Reference"]}', encoding="utf-8")
    assert cli.cli(["run", "--dry-run", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["harness"] == "auto" and plan["effective_harness"] == "codex"
    assert cli.cli(["run", "--harness", "pi"]) == 2
    assert "Install Pi Coding Agent" in capsys.readouterr().err


def test_codex_extra_args_override_sandbox_and_approval_defaults(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    cases = [
        (("--skip-git-repo-check", "-s", "read-only"), False, True),
        (("--sandbox=danger-full-access", "-a", "never"), False, False),
        (("--approve-for-me",), False, False),
        (("--dangerously-bypass-approvals-and-sandbox",), False, False),
        (("-c", 'sandbox_mode="read-only"', "-c", 'approvals_reviewer="user"'), False, False),
        (("--config=approval_policy=\"on-request\"",), True, False),
    ]
    for extra_args, expect_sandbox, expect_reviewer in cases:
        harness = CodexCliHarness(HarnessConfig(extra_args=extra_args))
        argv, _ = harness.build_command(
            HarnessTask("Study"),
            binary="/bin/codex",
            working_dir=work,
            mcp_config_path=None,
        )
        assert argv.count("--skip-git-repo-check") == 1
        assert ("workspace-write" in argv) is expect_sandbox
        assert ('approvals_reviewer="auto_review"' in argv) is expect_reviewer


def test_codex_parses_tool_call_items_and_prefers_final_answer_phase(fake_cli, tmp_path):
    stream = [
        {"type": "thread.started", "thread_id": "t-1"},
        {"type": "item.started", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "tool_call", "tool": "exec"}},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "commentary", "text": "Working..."},
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "final_answer", "text": "Final report"},
        },
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "phase": "commentary", "text": "Trailing note"},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 4, "output_tokens": 2}},
    ]
    binary = fake_cli(
        "codex",
        f"""
        import json, sys
        sys.stdin.read()
        for event in {stream!r}:
            print(json.dumps(event), flush=True)
        """,
    )
    work = tmp_path / "work"
    work.mkdir()
    result = CodexCliHarness(HarnessConfig(binary=str(binary))).run_task(
        HarnessTask("Study", working_dir=work)
    )
    assert result.ok
    assert result.output_text == "Final report"
    assert [e.kind for e in result.events if e.kind in ("tool_call", "tool_result")] == [
        "tool_call",
        "tool_result",
    ]

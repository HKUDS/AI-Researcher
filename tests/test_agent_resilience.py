import asyncio
import importlib
import json
import os
import runpy
import shlex
import socket
import sys
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import dotenv
import pytest

import global_state
from research_agent.response_utils import (
    parse_json_object,
    response_text,
    selected_reference_papers,
)

ROOT = Path(__file__).resolve().parents[1]


def stub(monkeypatch, name, **values):
    module = ModuleType(name)
    vars(module).update(values)
    monkeypatch.setitem(sys.modules, name, module)
    return module


@pytest.fixture
def offline_inno(monkeypatch):
    stub(monkeypatch, "research_agent.inno", __path__=[str(ROOT / "research_agent" / "inno")])
    monkeypatch.setattr(dotenv, "load_dotenv", lambda: False)
    monkeypatch.setitem(sys.modules, "research_agent.constant", ModuleType("research_agent.constant"))
    vars(sys.modules["research_agent.constant"]).update(
        runpy.run_path(str(ROOT / "research_agent" / "constant.py"))
    )
    return monkeypatch


@pytest.mark.parametrize("content", [None, "", "  ", "not JSON", "null", "[]"])
def test_invalid_json_is_reported_without_decoder_error(content, caplog):
    assert parse_json_object(content, context="Prepare Agent") is None
    assert "Prepare Agent" in caplog.text
    assert "Expecting value" not in caplog.text


def test_json_from_markdown_and_prepare_output(caplog):
    assert parse_json_object('```json\n{"answer": 42}\n```', context="agent") == {"answer": 42}
    text = 'Selected repositories. {"reference_papers": ["A {paper}"]} Next step.'
    source_papers = [{"reference": "Benchmark paper"}]
    assert selected_reference_papers(text, {}, source_papers) == ["A {paper}"]
    assert selected_reference_papers(None, {}, source_papers) == ["Benchmark paper"]
    assert "Using instance references" in caplog.text


@pytest.fixture
def agent_runtime(offline_inno):
    monkeypatch = offline_inno
    runtime_logger = Mock()
    logger_manager = SimpleNamespace(get_logger=lambda: runtime_logger)
    api = stub(
        monkeypatch, "litellm", ContextWindowExceededError=type("ContextError", (Exception,), {}),
        BadRequestError=type("RequestError", (Exception,), {}), ChatCompletionToolParam=dict,
        completion=Mock(), acompletion=AsyncMock(),
    )
    stub(monkeypatch, "litellm.types")
    stub(monkeypatch, "litellm.types.utils", Message=SimpleNamespace)
    stub(monkeypatch, "litellm.exceptions", APIError=type("APIError", (Exception,), {}))
    stub(
        monkeypatch, "research_agent.inno.util", function_to_json=Mock(), debug_print=Mock(),
        merge_chunk=Mock(), pretty_print_messages=Mock(),
        single_select_menu=Mock(side_effect=AssertionError("Unexpected terminal prompt")),
    )

    class Response(SimpleNamespace):
        def __init__(self, messages, agent=None, context_variables=None):
            super().__init__(messages=messages, agent=agent, context_variables=context_variables or {})

    stub(
        monkeypatch, "research_agent.inno.types", Agent=SimpleNamespace, AgentFunction=object,
        Message=SimpleNamespace, ChatCompletionMessageToolCall=SimpleNamespace,
        Function=object, Response=Response, Result=SimpleNamespace,
    )
    stub(
        monkeypatch, "research_agent.inno.logger",
        MetaChainLogger=Mock(), LoggerManager=logger_manager,
    )
    stub(monkeypatch, "httpx", RemoteProtocolError=Exception, ConnectError=Exception)
    stub(monkeypatch, "openai", AsyncOpenAI=Mock())
    stub(
        monkeypatch, "tenacity", retry=lambda **_: lambda func: func, stop_after_attempt=Mock(),
        wait_exponential=Mock(), retry_if_exception_type=Mock(), RetryCallState=object,
    )
    stub(
        monkeypatch, "research_agent.inno.memory.utils",
        encode_string_by_tiktoken=Mock(), decode_tokens_by_tiktoken=Mock(),
    )
    stub(monkeypatch, "research_agent.inno.workflow", __path__=[])
    monkeypatch.setattr(sys.modules["research_agent.inno"], "Agent", SimpleNamespace, raising=False)
    core = importlib.import_module("research_agent.inno.core")
    yield core
    for module in (core.__name__, "research_agent.inno.fn_call_converter"):
        sys.modules.pop(module, None)
    api.acompletion.assert_not_awaited()


@pytest.mark.parametrize("content", [None, "", "   "])
def test_survey_handoff_retains_notes_on_blank_final_response(agent_runtime, content, tmp_path):
    client = agent_runtime.MetaChain()
    message = SimpleNamespace(
        content=content, tool_calls=None,
        model_dump_json=lambda: json.dumps({"role": "assistant", "content": content}),
    )
    client.try_completion_with_truncation = AsyncMock(
        return_value=SimpleNamespace(choices=[SimpleNamespace(message=message)])
    )
    cache_module = runpy.run_path(str(ROOT / "research_agent/inno/workflow/flowcache.py"))
    survey = SimpleNamespace(name="Survey Agent", tool_choice="required")
    step = cache_module["AgentModule"](survey, client, str(tmp_path))

    notes = [{"definition": "Projection", "math_formula": "P²=P"}]
    messages = [{"role": "user", "content": "Review the research idea"}]
    result, context = asyncio.run(step(messages, {"notes": notes}))
    handoff = json.loads(response_text(result, agent=survey.name, notes=context["notes"]))

    assert handoff["notes"] == notes
    assert "did not provide a final response" in handoff["error"]
    client.try_completion_with_truncation.assert_awaited_once()


def test_invalid_tool_arguments_are_returned_as_tool_errors(agent_runtime):
    client = agent_runtime.MetaChain()
    invoked = Mock()

    def example_tool():
        invoked()

    tool_call = SimpleNamespace(id="one", function=SimpleNamespace(name="example_tool", arguments=None))
    response = client.handle_tool_calls([tool_call], [example_tool], {}, False)
    assert response.messages[0]["tool_call_id"] == "one"
    assert "Expected a JSON object" in response.messages[0]["content"]
    invoked.assert_not_called()


def test_converter_preserves_null_content_tool_calls(agent_runtime):
    converter = sys.modules["research_agent.inno.fn_call_converter"]
    call = {"type": "function", "id": "one", "function": {"name": "example", "arguments": "{}"}}
    messages = [{"role": "assistant", "content": None, "tool_calls": [call]}]
    converted = converter.convert_fncall_messages_to_non_fncall_messages(messages, [])
    assert "<function=example>" in converted[0]["content"]
    plain = converter.convert_fn_messages_to_non_fn_messages(messages)
    assert "use the tool named example" in plain[0]["content"]
    assert converter.convert_non_fncall_messages_to_fncall_messages(
        [{"role": "assistant", "content": None}], []
    ) == [{"role": "assistant", "content": ""}]


def test_cached_flows_can_run_without_a_terminal(agent_runtime, tmp_path, monkeypatch):
    cache = runpy.run_path(str(ROOT / "research_agent/inno/workflow/flowcache.py"))
    client = Mock()
    client.run_async = AsyncMock(return_value=SimpleNamespace(messages=[], context_variables={}))
    step = cache["AgentModule"](SimpleNamespace(name="Survey Agent"), client, str(tmp_path))
    step.save_cache("Survey Agent", [{"role": "assistant", "content": None}], context_variables={})

    calls = []

    def download():
        calls.append(True)
        return "New data"

    tool = cache["ToolModule"](download, str(tmp_path))
    tool.save_cache(download, {}, "Old data")
    monkeypatch.setattr(global_state, "INTERACTIVE_CACHE", SimpleNamespace(get=lambda: False))
    messages, _ = asyncio.run(step([{"role": "user", "content": "Prompt"}], {}))

    assert len(messages) == 1
    assert tool({}) == "New data"
    assert calls == [True]
    client.run_async.assert_awaited_once()


@pytest.mark.skipif(os.name != "posix", reason="Command servers run Bash on POSIX")
@pytest.mark.parametrize("server_path", ["docker/tcp_server.py", "research_agent/inno/tcp_server.py"])
def test_command_timeout_preserves_partial_output_and_kills_children(server_path, tmp_path):
    server = runpy.run_path(str(ROOT / server_path))
    # A child holding the output pipe must be killed along with its shell.
    executable = shlex.quote(sys.executable)
    slow_code = "import time; time.sleep(30)"
    command = f"printf partial; {executable} -c {shlex.quote(slow_code)} & wait"
    chunks = []
    status, output = server["execute_command"](command, tmp_path, 0.2, lambda chunk, _: chunks.append(chunk))
    assert status == 124
    assert output.startswith("partial")
    assert "timed out after 0.2 seconds" in output
    assert "".join(chunks) == "partial"


def test_command_timeout_is_forwarded_over_the_streaming_protocol(offline_inno, tmp_path):
    server = runpy.run_path(str(ROOT / "docker/tcp_server.py"))
    execute = Mock(return_value=(124, "command timed out"))
    server["handle_connection"].__globals__["execute_command"] = execute

    wire = BytesIO()
    server_socket = Mock()
    server_socket.recv.side_effect = lambda size: wire.read(min(4096, size))
    replies = BytesIO()
    server_socket.sendall.side_effect = replies.write

    def send(request):
        wire.write(request)
        wire.seek(0)
        server["handle_connection"](server_socket, tmp_path, 600)
        replies.seek(0)

    client_socket = Mock()
    client_socket.__enter__ = Mock(return_value=client_socket)
    client_socket.__exit__ = Mock(return_value=False)
    client_socket.sendall.side_effect = send
    client_socket.recv.side_effect = replies.read
    env = runpy.run_path(str(ROOT / "research_agent/inno/environment/docker_env.py"))
    offline_inno.setattr(env["socket"], "socket", lambda *_: client_socket)

    instance = env["DockerEnv"]({"container_name": "test", "workplace_name": "workplace", "communication_port": 8000})
    command = "echo ☀ " + "x" * 5000
    assert instance.run_command(command, timeout=0.5) == {"status": 124, "result": "command timed out"}
    assert execute.call_args.args[:3] == (command, tmp_path, 0.5)


def test_socket_timeout_keeps_received_output(offline_inno):
    env = runpy.run_path(str(ROOT / "research_agent/inno/environment/docker_env.py"))
    conn = Mock()
    conn.__enter__ = Mock(return_value=conn)
    conn.__exit__ = Mock(return_value=False)
    conn.recv.side_effect = [b'{"type":"chunk","data":"partial"}\n', socket.timeout]
    offline_inno.setattr(env["socket"], "socket", lambda *_: conn)
    instance = env["DockerEnv"]({"container_name": "test", "workplace_name": "workplace", "communication_port": 8000})
    stream = Mock()

    result = instance.run_command("echo partial", stream, timeout=2)

    assert result["status"] == 124
    assert result["result"].startswith("partial")
    assert "command timeout 2 seconds" in result["result"]
    assert any(0 < call.args[0] <= 7 for call in conn.settimeout.call_args_list)
    stream.assert_called_once_with("partial")


@pytest.mark.parametrize(("status", "event"), [(0, "completion"), (124, "timeout")])
def test_terminal_command_logs_start_and_outcome(offline_inno, status, event):
    monkeypatch = offline_inno
    docker = runpy.run_path(str(ROOT / "research_agent/inno/environment/docker_env.py"))
    stub(monkeypatch, "research_agent.inno.environment.docker_env", **{
        key: docker[key] for key in ("DockerEnv", "DockerConfig")
    })
    logger = Mock()
    stub(monkeypatch, "research_agent.inno.logger", LoggerManager=SimpleNamespace(get_logger=lambda: logger), MetaChainLogger=Mock())
    stub(monkeypatch, "research_agent.inno.registry", register_tool=lambda _: lambda fn: fn)
    stub(
        monkeypatch, "research_agent.inno.environment.markdown_browser.requests_markdown_browser",
        RequestsMarkdownBrowser=Mock(),
    )
    stub(monkeypatch, "tiktoken")
    stub(monkeypatch, "rich.console", Console=Mock())
    terminal = runpy.run_path(str(ROOT / "research_agent/inno/tools/terminal_tools.py"))
    execute = terminal["execute_command"].__wrapped__
    env = Mock()
    env.run_command.return_value = {"status": status, "result": "output"}

    assert execute("printf hello", env, timeout=3) == env.run_command.return_value
    assert env.run_command.call_args.kwargs == {"timeout": 3}
    start, outcome = [call.args[0] for call in logger.info.call_args_list]
    assert "event=start command='printf hello'" in start
    assert f"event={event} command='printf hello'" in outcome
    assert "elapsed_seconds=" in outcome
    assert f"exit_status={status}" in outcome


def test_native_platform_omits_platform_option(offline_inno, tmp_path):
    offline_inno.setattr(sys.modules["research_agent.constant"], "PLATFORM", "")
    env = runpy.run_path(str(ROOT / "research_agent/inno/environment/docker_env.py"))
    result = SimpleNamespace(stdout="", stderr="", returncode=0)
    run = Mock(return_value=result)
    offline_inno.setattr(env["subprocess"], "run", run)
    instance = env["DockerEnv"]({
        "container_name": "test", "workplace_name": "workplace", "communication_port": 8000,
        "local_root": str(tmp_path),
    })
    instance.wait_for_container_ready = Mock(return_value=True)

    instance.init_container()

    docker_run = run.call_args.args[0]
    assert docker_run[:2] == ["docker", "run"]
    assert "--platform" not in docker_run
    assert docker_run[-1] == env["BASE_IMAGES"]

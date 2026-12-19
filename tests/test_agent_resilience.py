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
from urllib.parse import parse_qs, urlsplit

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
    stub(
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


@pytest.mark.parametrize("kind", ["dict", "object"])
@pytest.mark.parametrize("has_null_calls", [False, True])
def test_agent_accepts_final_messages_without_tool_calls(agent_runtime, kind, has_null_calls):
    client = agent_runtime.MetaChain()
    fields = {"role": "assistant", "content": "Answer"}
    if has_null_calls:
        fields["tool_calls"] = None
    if kind == "dict":
        completion = {"choices": [{"message": fields}]}
    else:
        completion = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(**fields))])
    agent_runtime.completion.return_value = completion
    agent_runtime.acompletion.return_value = completion
    agent = SimpleNamespace(name="Test Agent", model="offline", instructions="", examples=[], functions=[], tool_choice=None)
    history = [{"role": "user", "content": "Prompt"}]
    sync_result = client.run(agent, history)
    async_result = asyncio.run(client.run_async(agent, history))
    for result in (sync_result, async_result):
        assert response_text(result.messages, agent=agent.name) == "Answer"
        assert result.messages[0]["sender"] == agent.name

    converter = sys.modules["research_agent.inno.fn_call_converter"]
    expected = [{"role": "assistant", "content": "Answer"}]
    assert converter.convert_fncall_messages_to_non_fncall_messages([fields], []) == expected
    assert converter.convert_fn_messages_to_non_fn_messages([fields]) == expected
    assert converter.convert_from_multiple_tool_calls_to_single_tool_call_messages([fields]) == [fields]
    assert response_text([SimpleNamespace(**fields)], agent=agent.name) == "Answer"


def test_async_agent_awaits_wrapped_completion_in_prompt_tool_mode(agent_runtime, monkeypatch):
    async def wrapped_completion():
        return {"choices": [{"message": {"content": "Answer"}}]}

    monkeypatch.setattr(agent_runtime, "NOT_USE_FN_CALL", ["offline"])
    agent_runtime.acompletion.side_effect = lambda **_: wrapped_completion()
    agent = SimpleNamespace(name="Test Agent", model="offline", instructions="", examples=[], functions=[], tool_choice="required")
    client = agent_runtime.MetaChain()
    history = [{"role": "user", "content": "Prompt"}]

    result = asyncio.run(client.run_async(agent, history, execute_tools=False))

    assert response_text(result.messages, agent=agent.name) == "Answer"
    agent_runtime.acompletion.assert_awaited_once()


def test_async_agent_dispatches_calls_from_mapping_completions(agent_runtime):
    def case_resolved(answer):
        return agent_runtime.Result(value=answer, agent=None, context_variables={}, image=None)

    agent_runtime.function_to_json.return_value = {"function": {"parameters": {"properties": {}, "required": []}}}
    agent_runtime.acompletion.return_value = {"choices": [{"message": {"tool_calls": [
        {"id": "example", "type": "function", "function": {"name": "case_resolved", "arguments": '{"answer":"Done"}'}},
    ]}}]}
    agent = SimpleNamespace(
        name="Test Agent", model="offline", instructions="", examples=[], functions=[case_resolved],
        tool_choice="required", handle_mm_func=None,
    )

    client = agent_runtime.MetaChain()
    result = asyncio.run(client.run_async(agent, [{"role": "user", "content": "Prompt"}], max_turns=2))

    assert result.messages[0]["role"] == "assistant"
    assert result.messages[1] == {"role": "tool", "tool_call_id": "example", "name": "case_resolved", "content": "Done"}
    assert response_text(result.messages, agent=agent.name) == "Done"


def test_sync_agent_rejects_and_closes_coroutine_from_client(agent_runtime):
    async def wrapped_completion():
        raise AssertionError("The synchronous API must not run the coroutine")

    pending = wrapped_completion()
    agent_runtime.completion.return_value = pending
    agent = SimpleNamespace(name="Test Agent", model="offline", instructions="", examples=[], functions=[], tool_choice=None)
    client = agent_runtime.MetaChain()

    with pytest.raises(TypeError, match="Use a synchronous client or the async agent API"):
        client.run(agent, [{"role": "user", "content": "Prompt"}])

    assert pending.cr_frame is None


def test_async_agent_reports_nonstandard_completion(agent_runtime):
    agent_runtime.acompletion.return_value = {"error": "unexpected provider payload"}
    agent = SimpleNamespace(name="Test Agent", model="offline", instructions="", examples=[], functions=[], tool_choice=None)
    result = asyncio.run(agent_runtime.MetaChain().run_async(agent, [{"role": "user", "content": "Prompt"}]))

    assert result.messages[0]["role"] == "error"
    assert "chat response with a choices list" in result.messages[0]["content"]


def test_paper_client_accepts_wrapped_completion_and_empty_choices(monkeypatch):
    class OfflineAPIError(Exception):
        pass

    stub(monkeypatch, "openai", RateLimitError=OfflineAPIError, APITimeoutError=OfflineAPIError, APIConnectionError=OfflineAPIError)
    stub(monkeypatch, "backoff", on_exception=lambda *_, **__: lambda fn: fn, expo=Mock())
    stub(monkeypatch, "tiktoken")
    module = runpy.run_path(str(ROOT / "benchmark_collection/utils/openai_utils.py"))
    client = module["GPTClient"].__new__(module["GPTClient"])
    client.model = "offline"

    async def wrapped_completion():
        return {"choices": [{"message": {"content": "Draft"}}]}

    create = AsyncMock(side_effect=lambda **_: wrapped_completion())
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    assert asyncio.run(client._get_response([], 0.7, 64)) == "Draft"
    create.side_effect = None
    create.return_value = {"choices": []}
    assert asyncio.run(client._get_response([], 0.7, 64)) is None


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


@pytest.mark.parametrize(("server_path", "default_port", "stream"), [
    ("research_agent/inno/tcp_server.py", 12345, False),
    ("research_agent/inno/environment/tcp_server.py", 12345, True),
    ("docker/tcp_server.py", 8000, True),
])
def test_tcp_servers_share_cli_flags_and_keep_startup_defaults(monkeypatch, server_path, default_port, stream):
    if "/environment/" in server_path:
        parent = runpy.run_path(str(ROOT / "research_agent/inno/tcp_server.py"))
        stub(monkeypatch, "tcp_server", **{name: parent[name] for name in ("activate_conda", "parse_args", "serve")})
        monkeypatch.setattr(sys, "path", sys.path.copy())

    server = runpy.run_path(str(ROOT / server_path))
    main = server["main"]
    serve = Mock()
    monkeypatch.setitem(main.__globals__, "serve", serve)

    main(["--workplace", "/custom/workplace", "--conda_path", "/custom/conda install", "--port", "12351"])

    assert serve.call_args.args == (12351, "/custom/workplace")
    assert serve.call_args.kwargs.get("stream", True) is stream
    assert serve.call_args.kwargs["prepare_command"]("echo ok") == (
        "source '/custom/conda install/etc/profile.d/conda.sh' && conda activate autogpt || exit $?\necho ok"
    )

    main([])

    assert serve.call_args.args == (default_port, "/workplace")
    prepare = serve.call_args.kwargs.get("prepare_command")
    if default_port == 8000:
        assert prepare is None
    else:
        assert "/micromamba/etc/profile.d/conda.sh" in prepare("echo ok")


@pytest.fixture
def github_search(offline_inno):
    monkeypatch = offline_inno
    request = Mock()
    request_error = type("RequestException", (Exception,), {})
    stub(monkeypatch, "requests", get=request, exceptions=SimpleNamespace(
        RequestException=request_error, HTTPError=request_error,
    ))
    stub(monkeypatch, "tenacity", retry=lambda **_: lambda fn: fn, stop_after_attempt=Mock(),
         wait_exponential=Mock(), retry_if_exception_type=Mock())
    stub(monkeypatch, "research_agent.inno.registry", register_tool=lambda _: lambda fn: fn)
    stub(monkeypatch, "research_agent.inno.tools.github_client", GitHubSearcher=Mock())
    search = runpy.run_path(str(ROOT / "research_agent/inno/tools/inno_tools/code_search.py"))
    return search["search_github_repos"], request


def github_repo(name, stars, created):
    return {
        "owner": {"login": "owner"}, "name": name, "description": "Example project",
        "html_url": f"https://github.com/owner/{name}", "stargazers_count": stars,
        "created_at": f"{created}T00:00:00Z", "language": "Python",
    }


def test_github_quality_gate_uses_stars_and_benchmark_age(github_search):
    search, request = github_search
    request.return_value = SimpleNamespace(status_code=200, json=lambda: {
        "items": [github_repo("quality", 10, "2021-02-28")],
    })

    result = search({"date_limit": "2024-02-29"}, "test query", limit=5)

    request.assert_called_once()
    query = parse_qs(urlsplit(request.call_args.args[0]).query)["q"]
    assert query == ["test query -user:lucidrains created:2021-02-28..2024-02-28 stars:>=10"]
    assert "Name: owner/quality" in result
    assert "without the star and age filters" not in result


def test_github_search_falls_back_to_original_query_after_no_quality_matches(github_search):
    search, request = github_search
    request.side_effect = [
        SimpleNamespace(status_code=200, json=lambda: {"items": []}),
        SimpleNamespace(status_code=200, json=lambda: {"items": [
            github_repo("fallback", 1, "2014-01-01"), github_repo("over-limit", 0, "2010-01-01"),
        ]}),
    ]

    result = search({"date_limit": "2024-01-01"}, "test", 1, min_stars=12, max_age_years=2)

    queries = [parse_qs(urlsplit(call.args[0]).query)["q"][0] for call in request.call_args_list]
    assert queries == [
        "test -user:lucidrains created:2022-01-01..2023-12-31 stars:>=12",
        "test -user:lucidrains created:<2024-01-01",
    ]
    assert "without the star and age filters" in result
    assert "Name: owner/fallback" in result
    assert "over-limit" not in result


def test_prepare_agent_prioritizes_only_valid_reference_urls(offline_inno):
    monkeypatch = offline_inno

    def agent(*, name, model, instructions, functions, tool_choice, parallel_tool_calls):
        return SimpleNamespace(name=name, model=model, instructions=instructions, functions=functions,
                               tool_choice=tool_choice, parallel_tool_calls=parallel_tool_calls)

    stub(monkeypatch, "research_agent.inno.types", Agent=agent, Result=SimpleNamespace)
    stub(monkeypatch, "research_agent.inno.registry", register_agent=lambda _: lambda fn: fn)
    stub(monkeypatch, "research_agent.inno.environment.docker_env", DockerEnv=object, with_env=Mock())
    tool_names = ("execute_command", "gen_code_tree_structure", "read_file", "terminal_page_down",
                  "terminal_page_to", "terminal_page_up")
    stub(monkeypatch, "research_agent.inno.tools.terminal_tools", **{name: Mock() for name in tool_names})
    module = runpy.run_path(str(ROOT / "research_agent/inno/agents/inno_agent/prepare_agent.py"))
    prepare = module["get_prepare_agent"]("offline", reference_codebases=[
        "https://github.com/Owner/repo.git", "https://github.com/default/only",
        "https://github.com.evil.example/owner/repo",
    ])
    invalid = [
        "https://github.com/owner/repo/issues", "https://github.com/owner/..",
        "https://github.com/owner/repo;unexpected", "https://github.com/owner/repo\nnext line",
        "https://example@github.com/owner/repo", "https://github.com/owner/repo?extra=1", 123,
    ]

    prompt = prepare.instructions({"reference_codebases": [
        "https://GitHub.com/owner/Repo/", "https://github.com/context/only", *invalid,
    ]})

    assert "Review these user-provided GitHub repositories first" in prompt
    assert "use them as fallback candidates" in prompt
    assert prompt.lower().count("https://github.com/owner/repo") == 1
    assert "https://github.com/default/only" in prompt
    assert "https://github.com/context/only" in prompt
    assert "evil.example" not in prompt
    assert all(str(value) not in prompt for value in invalid)
    assert "https://github.com/Owner/repo" in prepare.instructions({})
    empty = module["get_prepare_agent"]("offline", reference_codebases={"bad": "input"})
    assert "user-provided GitHub repositories" not in empty.instructions({"reference_codebases": invalid})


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

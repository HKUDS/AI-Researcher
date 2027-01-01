import io
import json
import os
import shlex
import subprocess
import sys
import tomllib
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import Mock

import pytest

from benchmark_collection import cli as benchmark_cli
from research_agent import cli as research_cli
from research_agent import search_providers
from research_agent.harness import HarnessConfig
from research_agent.harness.prompts import compose_system_prompt
from research_agent.inno.environment import local_sandbox
from research_agent.mcp import (
    MCP_PROTOCOL_VERSION,
    ScientificMcpServer,
    build_mcp_server_config,
    create_scientific_tools,
    format_mcp_config,
)
from research_agent.skills import (
    discover_skills,
    get_skill,
    load_skill_content,
    parse_skill_frontmatter,
    skills_for_stage,
)

ROOT = Path(__file__).resolve().parents[1]
SKILLS = {
    "code-implementation": "implement",
    "experiment-design": "plan",
    "idea-generation": "idea",
    "literature-survey": "survey",
    "paper-writing": "paper",
}
TOOLS = {
    "scientific_search",
    "arxiv_paper_search",
    "list_benchmarks",
    "inspect_benchmark",
    "list_scientific_skills",
    "read_scientific_skill",
    "list_workspace_files",
    "read_workspace_file",
    "get_runtime_diagnostics",
}


def request(method, params=None, *, request_id=1):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        **({"params": params} if params is not None else {}),
    }


def call(server, name, /, **arguments):
    result = server.handle_request(
        request("tools/call", {"name": name, "arguments": arguments})
    )
    return result["result"]


def tool_data(server, name, /, **arguments):
    result = call(server, name, **arguments)
    assert result["isError"] is False, result
    return json.loads(result["content"][0]["text"])


def write_skill(directory, body, *, stage="survey", name="literature-survey"):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: A custom skill\nstage: {stage}\n"
        f"tags: [test]\ntools: []\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def symlink(path, target):
    try:
        path.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        pytest.skip("This filesystem does not permit symlinks")


@pytest.fixture
def server(tmp_path):
    return ScientificMcpServer(workspace=tmp_path, env={})


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(
        search_providers.requests.Session,
        "request",
        Mock(side_effect=AssertionError("Network call")),
    )
    monkeypatch.setattr(
        local_sandbox,
        "is_docker_available",
        Mock(side_effect=AssertionError("Docker probe")),
    )


def test_bundled_skill_catalog_and_package_data():
    skills = discover_skills()
    assert {skill.name: skill.stage for skill in skills} == SKILLS
    assert [skill.name for skill in skills] == sorted(SKILLS)
    for skill in skills:
        assert skill.description and skill.path.is_file()
        assert isinstance(skill.tags, tuple) and skill.tags
        assert isinstance(skill.tools, tuple) and set(skill.tools) <= (
            TOOLS | {"run_sandbox_command"}
        )
        assert skill.to_dict()["path"] == str(skill.path)
        assert skills_for_stage(skill.stage) == (skill.path,)
    assert skills_for_stage("experiment") == ()

    setup = ConfigParser()
    setup.read(ROOT / "setup.cfg", encoding="utf-8")
    assert "skills/*/SKILL.md" in setup["options.package_data"]["research_agent"]
    config = HarnessConfig(skill_paths=skills_for_stage("survey"))
    prompt = compose_system_prompt("Research task", config.skill_paths)
    assert prompt.startswith("Research task\n\n")
    assert load_skill_content("literature-survey").strip() in prompt


def test_skill_frontmatter():
    metadata, body = parse_skill_frontmatter(
        "---\r\nname: literature-survey\r\ndescription: 'Read: primary literature'\r\n"
        "# A comment\r\ntags: [science, \"papers, reports\", 'notes']\r\n"
        "tools: []\r\n---\r\n\r\n# Instructions\r\n"
    )
    assert metadata == {
        "name": "literature-survey",
        "description": "Read: primary literature",
        "tags": ["science", "papers, reports", "notes"],
        "tools": [],
    }
    assert body == "# Instructions\r\n"
    assert parse_skill_frontmatter("# Standalone\n") == ({}, "# Standalone\n")
    with pytest.raises(ValueError, match="closing delimiter"):
        parse_skill_frontmatter("---\nname: incomplete\n")
    with pytest.raises(ValueError, match="frontmatter field"):
        parse_skill_frontmatter("---\nname: first\nname: second\n---\n")


def test_extra_catalogs_override_and_add_skills(tmp_path):
    first, last = tmp_path / "first", tmp_path / "last"
    write_skill(first / "custom", "# First override")
    custom = write_skill(
        first / "new-skill", "# Repeat an experiment", name="repeat", stage="experiment"
    )
    override = write_skill(last, "# Second override", stage="plan")
    directories = (first, last)

    assert get_skill("literature-survey", directories).path == override
    assert skills_for_stage("survey", directories) == ()
    assert skills_for_stage("experiment", directories) == (custom,)
    assert (
        load_skill_content("literature-survey", extra_dirs=directories)
        == "# Second override\n"
    )
    assert load_skill_content(
        "literature-survey", extra_dirs=directories, include_frontmatter=True
    ).startswith("---\n")
    with pytest.raises(ValueError, match="Unknown scientific skill"):
        get_skill("missing", directories)

    server = ScientificMcpServer(extra_skill_dirs=directories, env={})
    assert (
        tool_data(server, "list_scientific_skills", stage="experiment")["skills"][0][
            "name"
        ]
        == "repeat"
    )
    assert (
        server.handle_request(request("resources/read", {"uri": "skill://repeat"}))[
            "result"
        ]["contents"][0]["text"]
        == "# Repeat an experiment\n"
    )


def test_initialize_ping_and_tool_discovery(server):
    assert server.handle_request(
        request("initialize", {"protocolVersion": "2024-11-05"})
    ) == {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {
                "name": "ai-researcher-scientific",
                "version": research_cli.package_version(),
            },
        },
    }
    for method in ("notifications/initialized", "notifications/other", "ping"):
        assert server.handle_request({"jsonrpc": "2.0", "method": method}) is None
    assert server.handle_request(request("ping", request_id="ping")) == {
        "jsonrpc": "2.0",
        "id": "ping",
        "result": {},
    }
    listing = server.handle_request(request("tools/list"))["result"]["tools"]
    assert {tool["name"] for tool in listing} == TOOLS
    assert all(
        tool["description"] and tool["inputSchema"]["type"] == "object"
        for tool in listing
    )
    for tool in listing:
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["annotations"]["idempotentHint"] is True
        assert tool["annotations"]["openWorldHint"] is (
            tool["name"] in {"scientific_search", "arxiv_paper_search"}
        )
    assert "run_sandbox_command" not in create_scientific_tools()
    exec_tools = {
        tool["name"]: tool
        for tool in create_scientific_tools(allow_exec=True).list_tools()
    }
    assert exec_tools["run_sandbox_command"]["annotations"] == {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    }


def test_search_tools(server, monkeypatch):
    record = search_providers.SearchResult(
        "Paper", "https://example.org/paper", "Abstract", "arxiv"
    )
    search = Mock(
        return_value=([record], "arxiv", {"semantic_scholar": "Request timed out."})
    )
    monkeypatch.setattr(search_providers, "search", search)
    result = tool_data(
        server, "scientific_search", query="topic", provider="academic", max_results=90
    )
    search.assert_called_once_with(
        "topic", providers="academic", max_results=25, env={}
    )
    assert result["results"][0]["title"] == "Paper"
    assert result["provider"] == "arxiv"
    assert result["errors"] == {"semantic_scholar": "Request timed out."}

    tool_data(server, "arxiv_paper_search", query="topic", max_results=0)
    search.assert_called_with("topic", providers="arxiv", max_results=1, env={})


def test_search_uses_explicit_environment_without_global_changes(tmp_path, monkeypatch):
    search = Mock(
        return_value=[
            search_providers.SearchResult("Title", "https://example.org", "", "tavily")
        ]
    )
    monkeypatch.setitem(
        search_providers._PROVIDERS,
        "tavily",
        search_providers._Provider(search, "TAVILY_API_KEY", requires_key=True),
    )
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    server = ScientificMcpServer(
        workspace=tmp_path,
        env={"SEARCH_PROVIDER": "tavily", "TAVILY_API_KEY": "test search credential"},
    )
    assert (
        tool_data(server, "scientific_search", query="research")["provider"] == "tavily"
    )
    search.assert_called_once_with(
        "research", 10, search_providers.DEFAULT_TIMEOUT, "test search credential"
    )
    assert "TAVILY_API_KEY" not in os.environ


def test_benchmark_tools(server):
    categories = tool_data(server, "list_benchmarks")["categories"]
    assert "one_layer_vq" in categories["vq"]
    filtered = tool_data(server, "list_benchmarks", category="vq")["categories"]
    assert filtered == {"vq": categories["vq"]}
    instance = tool_data(
        server, "inspect_benchmark", category="vq", instance_id="one_layer_vq"
    )
    assert instance["instance_id"] == "one_layer_vq"
    assert "arxiv.org" in instance["url"]
    assert instance["source_papers"] and instance["tasks"] == ["task1", "task2"]
    assert "reference_codebases" in instance
    assert call(server, "list_benchmarks", category="../vq")["isError"]
    assert call(server, "inspect_benchmark", category="vq", instance_id="../other")[
        "isError"
    ]


def test_benchmark_tools_reject_symlink_escape(tmp_path, server, monkeypatch):
    root = tmp_path / "benchmarks"
    category = root / "test"
    category.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"instance_id": "outside"}', encoding="utf-8")
    symlink(category / "outside.json", outside)
    monkeypatch.setattr(benchmark_cli, "BENCHMARK_ROOT", root)
    assert tool_data(server, "list_benchmarks")["categories"] == {}
    assert call(server, "inspect_benchmark", category="test", instance_id="outside")[
        "isError"
    ]


def test_skill_tools_resources_and_prompts(server):
    skills = tool_data(server, "list_scientific_skills", stage="survey")["skills"]
    assert [skill["name"] for skill in skills] == ["literature-survey"]
    body = load_skill_content("literature-survey")
    assert call(server, "read_scientific_skill", name="literature-survey")[
        "content"
    ] == [{"type": "text", "text": body}]
    assert call(server, "read_scientific_skill", name="missing")["isError"]

    resources = server.handle_request(request("resources/list"))["result"]["resources"]
    assert {resource["uri"] for resource in resources} == {
        f"skill://{name}" for name in SKILLS
    }
    uri = "skill://literature-survey"
    assert server.handle_request(request("resources/read", {"uri": uri}))["result"] == {
        "contents": [{"uri": uri, "mimeType": "text/markdown", "text": body}]
    }
    prompts = server.handle_request(request("prompts/list"))["result"]["prompts"]
    assert {prompt["name"] for prompt in prompts} == {
        f"skill:{name}" for name in SKILLS
    }
    assert prompts[0]["arguments"] == [
        {
            "name": "topic",
            "description": "Optional research topic or task focus",
            "required": False,
        }
    ]
    prompt = server.handle_request(
        request(
            "prompts/get",
            {
                "name": "skill:literature-survey",
                "arguments": {"topic": "Model evaluation"},
            },
        )
    )["result"]
    assert prompt["description"] == get_skill("literature-survey").description
    assert prompt["messages"] == [
        {
            "role": "user",
            "content": {
                "type": "text",
                "text": f"Research topic: Model evaluation\n\n{body}",
            },
        }
    ]


@pytest.mark.parametrize(
    ("method", "params", "code"),
    [
        ("unknown", {}, -32601),
        ("tools/list", [], -32602),
        ("tools/call", {"name": "missing"}, -32602),
        ("tools/call", {"name": []}, -32602),
        ("tools/call", {"name": "run_sandbox_command"}, -32602),
        ("tools/call", {"name": "scientific_search", "arguments": []}, -32602),
        ("tools/call", {"name": "scientific_search"}, -32602),
        (
            "tools/call",
            {"name": "scientific_search", "arguments": {"query": 2}},
            -32602,
        ),
        (
            "tools/call",
            {
                "name": "scientific_search",
                "arguments": {"query": "q", "max_results": True},
            },
            -32602,
        ),
        (
            "tools/call",
            {"name": "list_benchmarks", "arguments": {"unknown": 10}},
            -32602,
        ),
        ("resources/read", {"uri": "skill://missing"}, -32602),
        ("resources/read", {"uri": "file:///etc/passwd"}, -32602),
        ("prompts/get", {"name": "skill:missing"}, -32602),
        (
            "prompts/get",
            {"name": "skill:literature-survey", "arguments": {"topic": True}},
            -32602,
        ),
    ],
)
def test_json_rpc_method_errors(server, method, params, code):
    response = server.handle_request(request(method, params))
    assert response["id"] == 1
    assert response["error"]["code"] == code


@pytest.mark.parametrize(
    ("message", "code"),
    [
        (b"{ incomplete", -32700),
        (b'{"id":NaN}', -32700),
        (b"\xff", -32700),
        (b"[]", -32600),
        (b'{"method":"ping"}', -32600),
        (b'{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
    ],
)
def test_json_rpc_invalid_messages(server, message, code):
    assert server.handle_message(message)["error"]["code"] == code


def test_workspace_files_are_bounded_and_relative(tmp_path, server):
    subdir = tmp_path / "runs"
    subdir.mkdir()
    (subdir / "a.txt").write_text("αβγδε", encoding="utf-8")
    (subdir / "b.txt").write_text("Second", encoding="utf-8")
    assert tool_data(server, "list_workspace_files", subdir="runs", max_entries=1) == {
        "files": ["runs/a.txt"],
        "truncated": True,
    }
    assert tool_data(server, "read_workspace_file", path="runs/a.txt", max_chars=3) == {
        "path": "runs/a.txt",
        "content": "αβγ",
        "truncated": True,
    }
    assert call(server, "read_workspace_file", path=str(subdir / "a.txt"))["isError"]
    assert call(server, "read_workspace_file", path="runs/../runs/a.txt")["isError"]
    assert call(server, "list_workspace_files", subdir="runs/..")["isError"]
    assert call(server, "list_workspace_files", subdir=r"..\other")["isError"]


def test_workspace_blocks_env_files(tmp_path, server):
    (tmp_path / ".env").write_text("secret", encoding="utf-8")
    (tmp_path / ".ENV.local").write_text("secret", encoding="utf-8")
    secret_directory = tmp_path / ".env.backup"
    secret_directory.mkdir()
    (secret_directory / "payload.txt").write_text("secret", encoding="utf-8")
    (tmp_path / "experiment.txt").write_text("public", encoding="utf-8")
    assert tool_data(server, "list_workspace_files")["files"] == ["experiment.txt"]
    for path in (".env", ".ENV.local", ".env.backup/payload.txt"):
        assert call(server, "read_workspace_file", path=path)["isError"]
    assert call(server, "list_workspace_files", subdir=".env.backup")["isError"]


def test_workspace_guards_symlinks(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    env_file = workspace / ".env"
    env_file.write_text("secret", encoding="utf-8")
    symlink(workspace / "escape.txt", outside)
    symlink(workspace / "escape", tmp_path)
    symlink(workspace / "profile.txt", env_file)
    server = ScientificMcpServer(workspace=workspace, env={})
    assert tool_data(server, "list_workspace_files")["files"] == []
    for name in ("escape.txt", "escape/outside.txt", "profile.txt"):
        assert call(server, "read_workspace_file", path=name)["isError"]
    assert call(server, "list_workspace_files", subdir="escape")["isError"]


def test_runtime_diagnostics_and_tool_errors_are_redacted(tmp_path, monkeypatch):
    canary = "credential canary with spaces"
    monkeypatch.setenv("TAVILY_API_KEY", "inherited credential canary")
    server = ScientificMcpServer(
        workspace=tmp_path,
        env={
            "LLM_PROVIDER": "openai",
            "LLM_API_KEY": canary,
            "COMPLETION_MODEL": canary,
            "LOCAL_PYTHON": canary,
            "TOKEN_USAGE_REPORT_PATH": canary,
            "HARNESS_MODEL": canary,
        },
    )
    data = tool_data(server, "get_runtime_diagnostics")
    assert set(data) == {"llm", "search", "sandbox", "budget", "harness"}
    assert data["llm"]["api_key_configured"] is True
    assert canary not in json.dumps(data)
    search = Mock(
        side_effect=RuntimeError(
            f"Provider failed: {canary}; inherited credential canary"
        )
    )
    monkeypatch.setattr(search_providers, "search", search)
    result = call(server, "scientific_search", query="test")
    assert result["isError"] is True
    assert result["content"][0]["text"] == "Provider failed: [redacted]; [redacted]"

    (tmp_path / "run.txt").write_text(canary, encoding="utf-8")
    assert (
        tool_data(server, "read_workspace_file", path="run.txt")["content"]
        == "[redacted]"
    )
    assert (
        tool_data(server, "read_workspace_file", path="run.txt", max_chars=4)["content"]
        == "[red"
    )
    search.side_effect = None
    search.return_value = ([], None, {canary: "Unexpected provider"})
    data = tool_data(server, "scientific_search", query="test")
    assert data["errors"] == {"[redacted]": "Unexpected provider"}


@pytest.mark.skipif(os.name != "posix", reason="Uses a POSIX shell")
def test_opt_in_sandbox_command_is_local_and_cannot_read_stdio(tmp_path):
    (tmp_path / "result.txt").write_text("local result", encoding="utf-8")
    server = ScientificMcpServer(workspace=tmp_path, allow_exec=True, env={})
    assert "run_sandbox_command" in server.tools
    command = shlex.join(
        [
            sys.executable,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "assert sys.stdin.read() == ''; print(Path('result.txt').read_text())"
            ),
        ]
    )
    assert tool_data(server, "run_sandbox_command", command=command) == {
        "status": 0,
        "result": "local result\n",
    }


@pytest.mark.parametrize(
    ("arguments", "timeout"), [({}, 60), ({"timeout": 0}, 1), ({"timeout": 999}, 600)]
)
def test_sandbox_command_timeout_is_bounded(tmp_path, monkeypatch, arguments, timeout):
    sandbox = Mock()
    enter = sandbox.return_value.__enter__ = Mock()
    sandbox.return_value.__exit__ = Mock()
    enter.return_value.run_command.return_value = {"status": 0, "result": "ok"}
    monkeypatch.setattr(local_sandbox, "LocalSandbox", sandbox)
    server = ScientificMcpServer(workspace=tmp_path, allow_exec=True, env={})
    tool_data(server, "run_sandbox_command", command="test-command", **arguments)
    enter.return_value.run_command.assert_called_once_with(
        "test-command", timeout=timeout
    )
    assert sandbox.call_args.args[0].inherit_stdin is False


def frame(payload, *, framed):
    message = json.dumps(payload).encode("utf-8")
    if framed:
        return f"Content-Length: {len(message)}\r\n\r\n".encode("ascii") + message
    return message + b"\n"


def read_frame(stream, *, framed):
    line = stream.readline()
    if framed:
        assert line.startswith(b"Content-Length:")
        assert stream.readline() == b"\r\n"
        line = stream.read(int(line.split(b":", 1)[1]))
    return json.loads(line)


@pytest.mark.parametrize("framed", [False, True])
def test_stdio_roundtrip(server, framed):
    messages = [
        request("initialize"),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        request("ping", request_id=2),
    ]
    source = io.BytesIO(b"".join(frame(message, framed=framed) for message in messages))
    destination = io.BytesIO()
    assert server.serve_stdio(source, destination) == 0
    destination.seek(0)
    assert (
        read_frame(destination, framed=framed)["result"]["protocolVersion"]
        == MCP_PROTOCOL_VERSION
    )
    assert read_frame(destination, framed=framed) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }
    assert destination.read() == b""


def test_mixed_stdio_and_truncated_frame(server):
    source = io.BytesIO(
        frame(request("ping"), framed=True)
        + frame(request("ping", request_id=2), framed=False)
        + b"Content-Length: 20\r\n\r\n{}"
    )
    destination = io.BytesIO()
    assert server.serve_stdio(source, destination) == 0
    destination.seek(0)
    assert read_frame(destination, framed=True)["id"] == 1
    assert read_frame(destination, framed=False)["id"] == 2
    assert read_frame(destination, framed=True)["error"]["code"] == -32700


def test_module_stdio_roundtrip(tmp_path):
    (tmp_path / "notes.txt").write_text("experiment notes", encoding="utf-8")
    messages = [
        request("initialize"),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        request("tools/list", request_id=2),
        request("tools/call", {"name": "list_scientific_skills"}, request_id=3),
        request(
            "tools/call",
            {"name": "read_workspace_file", "arguments": {"path": "notes.txt"}},
            request_id=4,
        ),
    ]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "research_agent",
            "mcp",
            "serve",
            "--workspace",
            str(tmp_path),
        ],
        input=b"".join(frame(message, framed=False) for message in messages),
        capture_output=True,
        cwd=ROOT,
        check=True,
        timeout=10,
    )
    assert proc.returncode == 0
    assert proc.stderr == b""
    replies = [json.loads(line) for line in proc.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["protocolVersion"] == MCP_PROTOCOL_VERSION
    assert {tool["name"] for tool in replies[1]["result"]["tools"]} == TOOLS
    assert len(json.loads(replies[2]["result"]["content"][0]["text"])["skills"]) == 5
    assert (
        json.loads(replies[3]["result"]["content"][0]["text"])["content"]
        == "experiment notes"
    )


def test_mcp_config_formats_and_harness_compatibility(tmp_path):
    default = build_mcp_server_config()
    assert default == {
        "ai-researcher": {
            "command": sys.executable,
            "args": ["-m", "research_agent", "mcp", "serve"],
        }
    }
    config = build_mcp_server_config(
        workspace=tmp_path,
        allow_exec=True,
        python_executable="custom python",
        server_name="custom.server",
    )
    assert HarnessConfig(mcp_servers=config).to_dict()["mcp_servers"] == config
    assert config["custom.server"]["args"][-3:] == [
        "--workspace",
        str(tmp_path),
        "--allow-exec",
    ]
    assert config["custom.server"]["command"] == "custom python"
    for fmt in ("json", "claude"):
        assert json.loads(format_mcp_config(config, fmt=fmt)) == {"mcpServers": config}
    assert tomllib.loads(format_mcp_config(config, fmt="codex")) == {
        "mcp_servers": config
    }
    assert format_mcp_config(default, fmt="codex").startswith(
        "[mcp_servers.ai-researcher]\n"
    )
    with pytest.raises(ValueError, match="configuration format"):
        format_mcp_config(config, fmt="invalid")


def test_cli_mcp_and_skills(capsys):
    assert research_cli.cli(["mcp", "tools", "--json", "--allow-exec"]) == 0
    assert {tool["name"] for tool in json.loads(capsys.readouterr().out)} == TOOLS | {
        "run_sandbox_command"
    }

    assert research_cli.cli(["mcp", "config", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mcpServers": build_mcp_server_config()
    }
    assert research_cli.cli(["mcp", "config", "--format", "codex"]) == 0
    assert tomllib.loads(capsys.readouterr().out) == {
        "mcp_servers": build_mcp_server_config()
    }

    assert research_cli.cli(["skills", "list", "--json"]) == 0
    assert {skill["name"] for skill in json.loads(capsys.readouterr().out)} == set(
        SKILLS
    )
    assert research_cli.cli(["skills", "show", "literature-survey"]) == 0
    assert capsys.readouterr().out.startswith("# Literature Survey\n")
    assert research_cli.cli(["skills", "show", "missing"]) == 2
    assert "Unknown scientific skill" in capsys.readouterr().err


def test_cli_custom_skills_and_redacted_output(tmp_path, capsys, monkeypatch):
    canary = "test skill credential canary"
    monkeypatch.setenv("LLM_API_KEY", canary)
    write_skill(tmp_path, f"# Local notes\n\n{canary}", stage="paper")
    assert (
        research_cli.cli(
            [
                "skills",
                "list",
                "--stage",
                "paper",
                "--skills-dir",
                str(tmp_path),
                "--json",
            ]
        )
        == 0
    )
    rows = json.loads(capsys.readouterr().out)
    assert [skill["name"] for skill in rows] == ["literature-survey", "paper-writing"]
    assert (
        research_cli.cli(
            [
                "skills",
                "show",
                "literature-survey",
                "--skills-dir",
                str(tmp_path),
                "--raw",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert (
        output.startswith("---\n") and canary not in output and "[redacted]" in output
    )
    assert research_cli.cli(["mcp", "config", "--server-name", canary]) == 0
    assert "[redacted]" in json.loads(capsys.readouterr().out)["mcpServers"]
    assert research_cli.cli(["mcp", "config", "--format", canary]) == 2
    assert canary not in capsys.readouterr().err

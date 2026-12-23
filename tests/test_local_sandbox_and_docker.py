import importlib
import inspect
import os
import re
import runpy
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call

import pytest

import main_ai_researcher as launcher
import research_agent
from research_agent.inno.environment import docker_env, local_sandbox
from research_agent.inno.environment.docker_env import DockerConfig, DockerEnv
from research_agent.inno.environment.local_sandbox import (
    LocalSandbox,
    LocalSandboxConfig,
    create_execution_env,
    resolve_execution_mode,
    summarize_sandbox_config,
)

ROOT = Path(__file__).resolve().parents[1]
posix_only = pytest.mark.skipif(os.name != "posix", reason="Exercises POSIX shell commands and process groups")


def docker_result(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(["docker"], returncode, stdout, stderr)


@pytest.fixture
def local(tmp_path):
    with LocalSandbox(LocalSandboxConfig("workplace", local_root=str(tmp_path / "run with spaces"))) as sandbox:
        yield sandbox


@pytest.fixture
def docker_config(tmp_path):
    return DockerConfig("paper_eval", "workplace", 8123, local_root=str(tmp_path))


def test_execution_mode_precedence_and_validation(monkeypatch):
    monkeypatch.delenv("EXECUTION_MODE", raising=False)
    assert local_sandbox.VALID_EXECUTION_MODES == ("docker", "local", "auto")
    assert resolve_execution_mode() == "docker"
    monkeypatch.setenv("EXECUTION_MODE", "   ")
    assert resolve_execution_mode() == "docker"
    monkeypatch.setenv("EXECUTION_MODE", "  LoCaL ")
    assert resolve_execution_mode() == "local"
    assert resolve_execution_mode(" AUTO ") == "auto"
    monkeypatch.setenv("EXECUTION_MODE", "invalid")
    with pytest.raises(ValueError, match="docker, local, auto"):
        resolve_execution_mode()
    assert resolve_execution_mode("docker") == "docker"


def test_lifecycle_uses_no_docker(monkeypatch, tmp_path):
    docker_run = Mock(side_effect=AssertionError("Docker should not be invoked by local lifecycle methods"))
    monkeypatch.setattr(subprocess, "run", docker_run)
    monkeypatch.setenv("LOCAL_PYTHON", sys.executable)
    sandbox = LocalSandbox(LocalSandboxConfig("workplace", local_root=str(tmp_path)))
    assert not sandbox.healthcheck()["workplace_exists"]
    with sandbox as env:
        env.start()
        assert env is sandbox
        assert env.docker_workplace == str(tmp_path / "workplace")
        assert env.healthcheck() == {
            "mode": "local",
            "ready": True,
            "workplace_exists": True,
            "workplace_writable": True,
            "local_workplace": env.local_workplace,
            "python_executable": sys.executable,
            "shell": env.shell,
        }
    sandbox.stop_container()
    sandbox.close()
    assert not sandbox.healthcheck()["ready"]
    assert sandbox.healthcheck()["workplace_exists"]
    docker_run.assert_not_called()


def test_run_command_errors_and_validation(local, monkeypatch):
    assert local.run_command(" \t ")["status"] == -1
    for timeout in (-1, float("nan"), float("inf"), 0):
        with pytest.raises(ValueError, match="positive"):
            local.run_command("echo hello", timeout=timeout)
    monkeypatch.setattr(local, "shell", str(Path(local.local_workplace) / "missing-shell"))
    result = local.run_command("echo hello")
    assert result["status"] == -1
    assert "missing-shell" in result["result"]
    local.close()
    assert local.run_command("echo hello")["status"] == -1


@posix_only
def test_run_command_streams_live_and_propagates_exit_code(local):
    checkpoint = Path(local.local_workplace) / "checkpoint"
    chunks = []
    code = (
        "import os, sys, time\n"
        "os.write(1, b'\\xe2')\n"
        "os.write(1, b'\\x98\\x80\\n')\n"
        "while not os.path.exists('checkpoint'):\n"
        "    time.sleep(0.01)\n"
        "print('error', file=sys.stderr)\n"
        "sys.exit(7)\n"
    )

    def stream(chunk):
        chunks.append(chunk)
        if "☀" in "".join(chunks):
            checkpoint.touch()

    result = local.run_command(f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}", stream, timeout=3)
    assert result == {"status": 7, "result": "☀\nerror\n"}
    assert "".join(chunks) == result["result"]


@posix_only
def test_run_command_prepends_python_directory_and_sets_environment(monkeypatch, tmp_path):
    bin_dir = tmp_path / "test venv" / "bin"
    bin_dir.mkdir(parents=True)
    executable = bin_dir / "python"
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$AI_RESEARCHER_SANDBOX_MODE" "$AI_RESEARCHER_WORKPLACE" "$PYTHONUNBUFFERED" "$TEST_EXTRA" "$TEST_HOST"\n')
    executable.chmod(0o755)
    monkeypatch.setenv("TEST_HOST", "inherited")
    config = LocalSandboxConfig(
        "workplace", str(tmp_path), python_executable=str(executable), extra_env={"TEST_EXTRA": "configured"}
    )

    with LocalSandbox(config) as sandbox:
        result = sandbox.run_command("python")
    assert result == {
        "status": 0,
        "result": f"local\n{sandbox.local_workplace}\n1\nconfigured\ninherited\n",
    }


@posix_only
def test_timeout_kills_process_group_and_keeps_partial_output(local, monkeypatch):
    kill_group = Mock(wraps=os.killpg)
    monkeypatch.setattr(os, "killpg", kill_group)
    monkeypatch.setenv("COMMAND_TIMEOUT", "0.3")
    chunks = []
    result = local.run_command("printf partial; sleep 30 & wait", chunks.append)
    assert result == {"status": 124, "result": "partial\nCommand timed out after 0.3 seconds."}
    assert "".join(chunks) == "partial"
    kill_group.assert_called_once()
    assert kill_group.call_args.args[1] == signal.SIGKILL


@posix_only
def test_stop_terminates_in_flight_commands(local):
    started = threading.Event()
    with ThreadPoolExecutor() as pool:
        future = pool.submit(local.run_command, "printf started; sleep 30 & wait", lambda _: started.set(), 3)
        try:
            assert started.wait(2)
        finally:
            local.stop()
        result = future.result(timeout=2)
    assert result == {"status": -signal.SIGKILL, "result": "started"}


@posix_only
def test_rewrite_virtual_paths_without_rewriting_host_paths(local):
    workspace = local.local_workplace
    host = shlex.quote(f"{workspace}/keep.txt")
    original = (
        f"""printf '%s\\n' /workplace/a '/workplace/a b' "/workplace/a c" {host} """
        "/tmp/workplace/x /workplace_2/x /tmp/key=/workplace/x"
    )
    rewritten = local.rewrite_command(original)
    assert host in rewritten
    assert local.run_command(original) == {
        "status": 0,
        "result": (
            f"{workspace}/a\n{workspace}/a b\n{workspace}/a c\n{workspace}/keep.txt\n"
            "/tmp/workplace/x\n/workplace_2/x\n/tmp/key=/workplace/x\n"
        ),
    }
    assert local.run_command('LOCATION="/workplace" && printf "%s" "$LOCATION"')["result"] == workspace


def test_resolve_path_checks_workplace_boundary(local, tmp_path):
    root = Path(local.local_workplace).resolve()
    assert local.resolve_path("/workplace") == root
    assert local.resolve_path("nested/file") == local.resolve_path("/workplace/nested/file") == root / "nested/file"
    assert local.resolve_path(str(root / "nested/file")) == root / "nested/file"
    for path in ("../outside", "/workplace/../outside", str(tmp_path / "outside")):
        with pytest.raises(ValueError, match="escapes the workplace"):
            local.resolve_path(path)

    unrestricted = LocalSandbox(LocalSandboxConfig("workplace", str(root.parent), allow_outside_workplace=True))
    assert unrestricted.resolve_path("/workplace/../outside") == root.parent / "outside"
    assert unrestricted.resolve_path(str(tmp_path / "outside")) == tmp_path / "outside"


@pytest.mark.parametrize("unsafe_member", ["../outside.txt", "/absolute.txt", "symlink", "existing_symlink"])
def test_setup_package_rejects_unsafe_members(tmp_path, unsafe_member):
    archive_path = tmp_path / "setup.tar.gz"
    workspace = tmp_path / "workplace"
    workspace.mkdir()
    if unsafe_member == "existing_symlink":
        if os.name != "posix":
            pytest.skip("Creating symlinks requires privileges on Windows")
        (workspace / unsafe_member).symlink_to(tmp_path / "outside.txt")
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.addfile(tarfile.TarInfo("valid.txt"), BytesIO())
        member = tarfile.TarInfo(unsafe_member)
        if unsafe_member == "symlink":
            member.type = tarfile.SYMTYPE
            member.linkname = "../outside.txt"
        archive.addfile(member)
    sandbox = LocalSandbox(LocalSandboxConfig("workplace", str(tmp_path), setup_package=str(archive_path)))

    with pytest.raises(ValueError, match="Setup archive member escapes|Unsupported setup archive member"):
        sandbox.init_container()
    assert not (tmp_path / "outside.txt").exists()
    assert not (workspace / "valid.txt").exists()
    assert not sandbox.healthcheck()["ready"]


def test_setup_package_extracts_regular_files(tmp_path):
    archive_path = tmp_path / "setup.tar"
    with tarfile.open(archive_path, "w") as archive:
        member = tarfile.TarInfo("nested/initial.txt")
        member.size = 4
        archive.addfile(member, BytesIO(b"data"))
    config = LocalSandboxConfig("workplace", str(tmp_path), setup_package=str(archive_path))
    with LocalSandbox(config) as sandbox:
        assert sandbox.resolve_path("nested/initial.txt").read_bytes() == b"data"


@pytest.fixture
def terminal_tools(monkeypatch):
    # The terminal tools only need a logger and a console for these tests.
    for name, attrs in {
        "research_agent.inno.logger": {
            "LoggerManager": SimpleNamespace(get_logger=lambda: Mock()),
            "MetaChainLogger": Mock(),
        },
        "tiktoken": {},
        "rich.console": {"Console": Mock()},
    }.items():
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    return runpy.run_path(str(ROOT / "research_agent/inno/tools/terminal_tools.py"))


@posix_only
def test_terminal_tools_work_end_to_end(local, terminal_tools, monkeypatch, tmp_path):
    # Provide only the programs used by the tools so tree is deterministically absent.
    bin_dir = tmp_path / "utilities"
    bin_dir.mkdir()
    for name in ("mkdir", "base64", "cat", "ls", "find"):
        (bin_dir / name).symlink_to(shutil.which(name))
    monkeypatch.setattr(local, "python_executable", sys.executable)
    shell = tmp_path / "test-shell"
    shell.write_text(f'#!/bin/sh\nPATH={shlex.quote(str(bin_dir))}\nexport PATH\nexec /bin/sh "$@"\n')
    shell.chmod(0o755)
    monkeypatch.setattr(local, "shell", str(shell))

    directory = "/workplace/source folder"
    file_path = f"{directory}/note.txt"
    assert "created successfully" in terminal_tools["create_directory"](directory, local)
    assert "File created" in terminal_tools["create_file"](file_path, "initial", local)
    assert "File created" in terminal_tools["write_file"](file_path, "updated café", local)
    assert "updated café" in terminal_tools["read_file"](file_path, local)
    assert "note.txt" in terminal_tools["list_files"](directory, local)
    assert "given path is a file" in terminal_tools["list_files"](file_path, local)
    assert str(local.resolve_path(file_path)) in terminal_tools["gen_code_tree_structure"](directory, local)
    tree = bin_dir / "tree"
    tree.write_text("#!/bin/sh\nprintf '%s\\n' 'tree output'\n")
    tree.chmod(0o755)
    assert "tree output" in terminal_tools["gen_code_tree_structure"](directory, local)
    assert local.local_workplace in terminal_tools["execute_command"]("pwd", local, timeout=2)
    script_path = f"{directory}/script.py"
    script = "import os, sys\nprint(sys.executable)\nprint(os.environ['TEST_MESSAGE'])\n"
    assert "File created" in terminal_tools["create_file"](script_path, script, local)
    result = terminal_tools["run_python"](local, script_path, env_vars={"TEST_MESSAGE": "hello world"})
    assert sys.executable in result
    assert "hello world" in result


@pytest.mark.parametrize("use_local", [False, True])
@pytest.mark.parametrize("doc", ["{docker_workplace}", "{local_workplace}", "{local_workplace} and {docker_workplace}", "plain {literal}"])
def test_with_env_substitutes_only_workplace_placeholders(docker_config, use_local, doc):
    env = LocalSandbox(docker_config) if use_local else DockerEnv(docker_config)

    def tool(text, env):
        return text, env

    tool.__doc__ = doc
    wrapped = docker_env.with_env(env)(tool)
    assert wrapped.__doc__ == doc.replace("{docker_workplace}", env.docker_workplace).replace(
        "{local_workplace}", env.local_workplace
    )
    assert tuple(inspect.signature(wrapped).parameters) == ("text",)
    assert wrapped("hello") == ("hello", env)


def test_factory_selects_backend_and_only_checks_docker_in_auto(docker_config, monkeypatch, caplog):
    check = Mock(side_effect=[(True, "available"), (False, "unavailable")])
    monkeypatch.setattr(local_sandbox, "is_docker_available", check)
    assert isinstance(create_execution_env(docker_config, "docker"), DockerEnv)
    assert isinstance(create_execution_env(docker_config, "local"), LocalSandbox)
    check.assert_not_called()
    assert isinstance(create_execution_env(docker_config, "auto"), DockerEnv)
    assert isinstance(create_execution_env(docker_config, "auto"), LocalSandbox)
    assert check.call_count == 2
    assert "Falling back to local execution" in caplog.text


def test_factory_accepts_local_config_when_selecting_docker(tmp_path):
    config = LocalSandboxConfig("workplace", str(tmp_path))
    env = create_execution_env(config, "docker")
    assert isinstance(env, DockerEnv)
    assert env.container_name == "workplace"
    assert env.communication_port == 12345


def test_diagnostics_keep_env_and_cli_output_private(monkeypatch):
    secret = "sensitive value"
    monkeypatch.setenv("OPENAI_API_KEY", secret)
    monkeypatch.setenv("LOCAL_PYTHON", sys.executable)
    monkeypatch.setattr(local_sandbox.shutil, "which", lambda _: "docker")
    probe = Mock(return_value=docker_result(stdout=secret, returncode=1, stderr=secret))
    monkeypatch.setattr(subprocess, "run", probe)

    summary = summarize_sandbox_config("local")
    assert summary == {"configured_mode": "local", "effective_mode": "local", "local_python": sys.executable}
    assert summarize_sandbox_config("auto")["effective_mode"] == "auto"
    probe.assert_not_called()
    assert summarize_sandbox_config("docker", check_docker=True)["effective_mode"] == "docker"
    summary = summarize_sandbox_config("auto", check_docker=True)
    assert summary["effective_mode"] == "local"
    assert summary["docker_available"] is False
    assert secret not in str(summary)

    probe.return_value = docker_result(stdout=secret)
    assert summarize_sandbox_config("auto", check_docker=True)["effective_mode"] == "docker"
    assert secret not in str(summarize_sandbox_config("auto", check_docker=True))


def test_docker_probe_handles_missing_cli_and_timeout(monkeypatch):
    monkeypatch.setattr(local_sandbox.shutil, "which", lambda _: None)
    run = Mock(side_effect=[FileNotFoundError, subprocess.TimeoutExpired(["docker"], 1)])
    monkeypatch.setattr(subprocess, "run", run)
    assert local_sandbox.is_docker_available()[0] is False
    run.assert_not_called()
    monkeypatch.setattr(local_sandbox.shutil, "which", lambda _: "docker")
    assert "not found" in local_sandbox.is_docker_available()[1]
    assert "timed out" in local_sandbox.is_docker_available(1)[1]
    run.assert_called_with(["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=1)


@pytest.mark.parametrize("name", ["-. /org/model:tag@revision", "paper_eval", "  @", "模型"])
def test_sanitize_container_name(name):
    sanitized = docker_env.sanitize_container_name(name)
    assert re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", sanitized)
    if name == "paper_eval":
        assert sanitized == name


def test_container_queries_require_exact_names(monkeypatch):
    run = Mock(side_effect=[
        docker_result("paper_eval_2\n"),
        docker_result("paper_eval_2\n"),
        docker_result("paper_eval_2\t0.0.0.0:9002->8000/tcp\n"),
        docker_result("paper_eval_2\n  paper_eval \n"),
        docker_result("paper_eval\n"),
        docker_result("paper_eval_2\t0.0.0.0:9002->8000/tcp\npaper_eval\t0.0.0.0:9001->8000/tcp\n"),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    assert not docker_env.check_container_exist("paper_eval")
    assert not docker_env.check_container_running("paper_eval")
    assert docker_env.check_container_ports("paper_eval") is None
    assert docker_env.check_container_exist("paper_eval")
    assert docker_env.check_container_running("paper_eval")
    assert docker_env.check_container_ports("paper_eval") == (9001, 8000)
    assert all("name=^paper_eval$" in args[0] for args, _ in run.call_args_list)


def test_init_creates_container_when_only_similarly_named_container_exists(docker_config, monkeypatch):
    run = Mock(side_effect=[docker_result("paper_eval_2\n"), docker_result()])
    monkeypatch.setattr(subprocess, "run", run)
    env = DockerEnv(docker_config)
    wait = Mock(return_value=True)
    monkeypatch.setattr(env, "wait_for_container_ready", wait)
    env.init_container()
    assert run.call_args.args[0][:2] == ["docker", "run"]
    wait.assert_called_once_with(timeout=60)


def test_docker_cli_missing_is_actionable_for_start_and_stop(docker_config, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=FileNotFoundError))
    env = DockerEnv(docker_config)
    for operation in (env.init_container, env.stop_container):
        with pytest.raises(RuntimeError, match=r"Docker CLI.*EXECUTION_MODE=local"):
            operation()


def test_docker_daemon_failure_includes_stderr(docker_config, monkeypatch):
    monkeypatch.setattr(subprocess, "run", Mock(return_value=docker_result(returncode=1, stderr="permission denied")))
    env = DockerEnv(docker_config)
    with pytest.raises(RuntimeError, match=r"permission denied.*EXECUTION_MODE=local"):
        env.init_container()


@pytest.mark.parametrize("started", [True, False])
def test_init_restarts_stopped_container_and_checks_readiness(docker_config, monkeypatch, started):
    run = Mock(side_effect=[
        docker_result("paper_eval\n"),
        docker_result("paper_eval_2\n"),
        docker_result() if started else docker_result(returncode=1, stderr="start failed"),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    env = DockerEnv(docker_config)
    wait = Mock(return_value=True)
    monkeypatch.setattr(env, "wait_for_container_ready", wait)
    if started:
        env.init_container()
        wait.assert_called_once_with(timeout=60)
    else:
        with pytest.raises(RuntimeError, match="start failed"):
            env.init_container()
        wait.assert_not_called()
    assert run.call_args.args[0] == ["docker", "start", "paper_eval"]


def test_running_container_syncs_port_and_supports_context_and_removal(docker_config, monkeypatch):
    run = Mock(side_effect=[
        docker_result("paper_eval\n"),
        docker_result("paper_eval\n"),
        docker_result("paper_eval\t127.0.0.1:9123->8000/tcp\n"),
        docker_result("paper_eval\n"),
        docker_result(),
        docker_result(),
    ])
    monkeypatch.setattr(subprocess, "run", run)
    env = DockerEnv(docker_config)
    with env as instance:
        assert instance is env
        assert env.communication_port == 9123
        health = env.healthcheck()
        assert health["ready"]
        assert health["mode"] == "docker"
    env.remove_container(force=True)
    assert run.call_args_list[-2:] == [
        call(["docker", "stop", "paper_eval"], capture_output=True, text=True),
        call(["docker", "rm", "--force", "paper_eval"], capture_output=True, text=True),
    ]


def test_docker_connection_error_returns_structured_result(docker_config, monkeypatch):
    conn = Mock()
    conn.connect.side_effect = ConnectionRefusedError("connection refused")
    manager = Mock()
    manager.__enter__ = Mock(return_value=conn)
    manager.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(docker_env.socket, "socket", Mock(return_value=manager))

    assert DockerEnv(docker_config).run_command("echo hello") == {
        "status": -1,
        "result": "Failed to connect to container 'paper_eval' on localhost:8123: connection refused",
    }


def test_markdown_browser_accepts_virtual_and_host_paths(local):
    browser_module = importlib.import_module("research_agent.inno.environment.markdown_browser")
    browser = browser_module.RequestsMarkdownBrowser(str(Path(local.local_workplace).parent), local.workplace_name)
    virtual = "/workplace/nested/workplace/file name.txt"
    host = str(Path(local.local_workplace) / "nested/workplace/file name.txt")
    assert browser._convert_docker_to_local(virtual) == host
    assert browser._convert_docker_to_local(host) == host
    assert browser._convert_local_to_docker(host) == virtual
    assert browser._convert_local_to_docker(virtual) == virtual
    assert browser._convert_local_to_docker(Path(host).as_uri()) == Path(virtual).as_uri()
    with pytest.raises(AssertionError, match="Path must be under"):
        browser._convert_docker_to_local("/workplace_2/wrong.txt")


@pytest.mark.parametrize("runner, mode", [
    ("run_infer_plan", launcher.DETAILED_IDEA_MODE),
    ("run_infer_idea", launcher.REFERENCE_IDEA_MODE),
])
def test_main_launcher_forwards_execution_mode(monkeypatch, tmp_path, runner, mode):
    (tmp_path / "research_agent").mkdir()
    monkeypatch.setattr(launcher, "PROJECT_DIR", tmp_path)
    monkeypatch.setattr(launcher, "ENV_FILE", tmp_path / ".env")
    run = Mock()
    monkeypatch.setattr(research_agent, runner, SimpleNamespace(main=run), raising=False)
    monkeypatch.setenv("EXECUTION_MODE", "local")
    launcher.main_ai_researcher("idea", "paper", mode)
    assert run.call_args.args[0].execution_mode == "local"


def test_launcher_cli_and_web_settings_expose_execution_mode(monkeypatch):
    assert launcher.get_args_research([]).execution_mode == "docker"
    assert launcher.get_args_research(["--execution_mode", "auto"]).execution_mode == "auto"
    monkeypatch.setitem(sys.modules, "gradio", ModuleType("gradio"))
    web = runpy.run_path(str(ROOT / "web_ai_researcher.py"))
    assert web["is_api_related"]("EXECUTION_MODE")
    assert web["is_api_related"]("LOCAL_PYTHON")

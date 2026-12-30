"""Native command execution for trusted workloads in a local workplace."""

from __future__ import annotations

import codecs
import logging
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from queue import Empty, Queue
from typing import TYPE_CHECKING, Any, BinaryIO, Dict, Optional, TypedDict

from research_agent.inno.tcp_server import (
    BUFFER_SIZE,
    DEFAULT_TIMEOUT,
    TIMEOUT_EXIT_CODE,
    command_timeout,
)

if TYPE_CHECKING:
    from research_agent.inno.environment.docker_env import DockerConfig, DockerEnv

VALID_EXECUTION_MODES = ("docker", "local", "auto")
logger = logging.getLogger(__name__)
_SHELL_WORD = re.compile(r"""(?:\\[\s\S]|'[^']*'|"(?:[^"\\]|\\[\s\S])*"|[^\s<>&;|()'"\\])+""")
_ASSIGNMENT = re.compile(r"(?:[A-Za-z_][A-Za-z0-9_]*|--?[A-Za-z0-9_-]+)=")


def resolve_execution_mode(mode: Optional[str] = None, *, env: Mapping[str, str] | None = None) -> str:
    """Normalize the explicit mode or read EXECUTION_MODE when it is omitted."""
    if mode is None:
        env = os.environ if env is None else env
        mode = env.get("EXECUTION_MODE", "").strip() or "docker"
    normalized = mode.strip().lower()
    if normalized not in VALID_EXECUTION_MODES:
        raise ValueError("Execution mode must be one of: docker, local, auto.")
    return normalized


@dataclass
class LocalSandboxConfig:
    workplace_name: str
    local_root: str = field(default_factory=os.getcwd)
    python_executable: Optional[str] = None
    shell: Optional[str] = None
    extra_env: Dict[str, str] = field(default_factory=dict)
    command_timeout: Optional[float] = None
    allow_outside_workplace: bool = False
    setup_package: Optional[str] = None
    container_name: Optional[str] = None
    communication_port: Optional[int] = None
    test_pull_name: str = "main"
    task_name: Optional[str] = None
    git_clone: bool = False
    inherit_stdin: bool = True


class CommandResult(TypedDict):
    status: int
    result: str


@contextmanager
def _output_reader(pipe: BinaryIO) -> Iterator[Callable[[float], bytes]]:
    if os.name == "posix":
        with selectors.DefaultSelector() as selector:
            selector.register(pipe, selectors.EVENT_READ)

            def read_ready(remaining: float) -> bytes:
                if not selector.select(max(0, remaining)):
                    raise TimeoutError
                return os.read(pipe.fileno(), BUFFER_SIZE)

            yield read_ready
        return

    # On Windows a subprocess pipe cannot be monitored with select.
    chunks: Queue[bytes | OSError] = Queue()

    def read_pipe() -> None:
        try:
            while chunk := pipe.read(BUFFER_SIZE):
                chunks.put(chunk)
            chunks.put(b"")
        except OSError as exc:
            chunks.put(exc)

    def read_chunk(remaining: float) -> bytes:
        try:
            chunk = chunks.get(timeout=max(0, remaining))
        except Empty:
            raise TimeoutError from None
        if isinstance(chunk, OSError):
            raise chunk
        return chunk

    threading.Thread(target=read_pipe, daemon=True).start()
    yield read_chunk


def _kill_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


def _default_shell() -> str:
    if os.name != "posix":
        return os.getenv("COMSPEC") or "cmd.exe"
    if os.access("/bin/bash", os.X_OK):
        return "/bin/bash"
    return shutil.which("sh") or os.getenv("SHELL") or "sh"


class LocalSandbox:
    """Execute host commands with workplace-relative paths and bounded lifetimes.

    Native commands run with the current user's filesystem permissions.
    """

    mode = "local"

    def __init__(self, config: LocalSandboxConfig | DockerConfig | dict[str, Any]) -> None:
        if isinstance(config, dict):
            config = LocalSandboxConfig(**config)
        elif not isinstance(config, LocalSandboxConfig):
            config = LocalSandboxConfig(**asdict(config))

        self.workplace_name = config.workplace_name
        self.local_workplace = os.path.abspath(os.path.join(config.local_root, config.workplace_name))
        self.docker_workplace = self.local_workplace
        self.python_executable = config.python_executable or os.getenv("LOCAL_PYTHON") or sys.executable
        self.shell = config.shell or _default_shell()
        self.allow_outside_workplace = config.allow_outside_workplace
        self._setup_package = config.setup_package
        self._extra_env = config.extra_env.copy()
        self._command_timeout = config.command_timeout
        self._inherit_stdin = config.inherit_stdin
        self._initialized = False
        self._active: set[subprocess.Popen[bytes]] = set()
        self._lock = threading.Lock()
        self._virtual_workplace = f"/{self.workplace_name}"

    def init_container(self) -> None:
        """Create the workplace and unpack its optional setup archive."""
        with self._lock:
            if self._initialized:
                return
            os.makedirs(self.local_workplace, exist_ok=True)
            if self._setup_package is not None:
                self._extract_setup_package(self._setup_package)
            self._initialized = True

    start = init_container

    def _extract_setup_package(self, setup_package: str) -> None:
        archive_path = Path(setup_package)
        if archive_path.parent == Path(".") and not archive_path.suffix and not archive_path.is_file():
            archive_path = Path("packages") / f"{setup_package}.tar.gz"

        root = Path(self.local_workplace).resolve()
        with tarfile.open(archive_path, "r:*") as archive:
            targets = []
            for member in archive.getmembers():
                relative = Path(member.name)
                target = (root / relative).resolve()
                if relative.anchor or ".." in relative.parts or not target.is_relative_to(root):
                    raise ValueError(f"Setup archive member escapes the workplace: {member.name!r}")
                if not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unsupported setup archive member: {member.name!r}")
                targets.append((member, target))

            for member, target in targets:
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                # Replace existing files without writing through pre-existing hard links.
                source = archive.extractfile(member)
                assert source is not None  # Regular members have a data stream.
                with source, tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staged:
                    staged_path = Path(staged.name)
                    try:
                        shutil.copyfileobj(source, staged)
                        staged.close()
                        staged_path.chmod(member.mode & 0o777)
                        staged_path.replace(target)
                    finally:
                        staged_path.unlink(missing_ok=True)

    def stop_container(self) -> None:
        """Stop active command groups and leave the workplace on disk."""
        with self._lock:
            self._initialized = False
            for process in self._active:
                _kill_process_group(process)
            for process in self._active:
                process.wait()

    stop = close = stop_container

    def __enter__(self) -> LocalSandbox:
        self.init_container()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop_container()

    def healthcheck(self) -> dict[str, str | bool]:
        exists = os.path.isdir(self.local_workplace)
        writable = exists and os.access(self.local_workplace, os.W_OK | os.X_OK)
        return {
            "mode": self.mode,
            "ready": self._initialized and writable,
            "workplace_exists": exists,
            "workplace_writable": writable,
            "local_workplace": self.local_workplace,
            "python_executable": self.python_executable,
            "shell": self.shell,
        }

    def resolve_path(self, path: str) -> Path:
        """Resolve a workplace-relative, virtual, or absolute host path."""
        root = Path(self.local_workplace).resolve()
        if path == self.local_workplace or path.startswith(self.local_workplace + os.sep):
            candidate = Path(path)
        elif path == self._virtual_workplace or path.startswith(self._virtual_workplace + "/"):
            candidate = root / path[len(self._virtual_workplace):].lstrip("/")
        else:
            candidate = root / path
        resolved = candidate.resolve()
        if not self.allow_outside_workplace and not resolved.is_relative_to(root):
            raise ValueError(f"Path escapes the workplace: {path!r}")
        return resolved

    def rewrite_command(self, command: str) -> str:
        """Translate virtual paths at shell word boundaries and quote the host prefix."""
        workplace = self.local_workplace
        virtual = self._virtual_workplace
        bare_host = shlex.quote(workplace) if os.name == "posix" else subprocess.list2cmdline([workplace])
        single_quoted_host = workplace.replace("'", "'\"'\"'")
        double_quoted_host = re.sub(r'([\\"$`])', r'\\\1', workplace)

        def starts_at(path: str, prefix: str) -> bool:
            return path == prefix or path.startswith((prefix + "/", prefix + "'", prefix + '"'))

        def replace(match: re.Match[str]) -> str:
            word = match[0]
            assignment = _ASSIGNMENT.match(word)
            start = assignment.end() if assignment else 0
            path = word[start:]
            if path.startswith("'"):
                quote, host = "'", single_quoted_host
            elif path.startswith('"'):
                quote, host = '"', double_quoted_host
            else:
                quote, host = "", bare_host
            contents_start = start + len(quote)
            path = word[contents_start:]
            if starts_at(path, host) or not starts_at(path, virtual):
                return word
            return word[:contents_start] + host + path[len(virtual):]

        return _SHELL_WORD.sub(replace, command)

    def run_command(
        self, command: str, stream_callback: Optional[Callable[[str], None]] = None, timeout: Optional[float] = None
    ) -> CommandResult:
        """Run a shell command and capture combined stdout and stderr."""
        if not command.strip():
            return {"status": -1, "result": "No command provided."}
        if timeout is None:
            timeout = self._command_timeout
        seconds = command_timeout(os.getenv("COMMAND_TIMEOUT", str(DEFAULT_TIMEOUT)) if timeout is None else timeout)
        environment = os.environ.copy()
        environment.update(
            PYTHONUNBUFFERED="1", AI_RESEARCHER_SANDBOX_MODE=self.mode, AI_RESEARCHER_WORKPLACE=self.local_workplace
        )
        environment.update(self._extra_env)
        python_dir = Path(self.python_executable).parent.absolute()
        environment["PATH"] = os.pathsep.join((str(python_dir), environment.get("PATH", os.defpath)))
        shell_flag = "/c" if os.name == "nt" and Path(self.shell).stem.lower() == "cmd" else "-c"
        try:
            with self._lock:
                if not self._initialized:
                    return {"status": -1, "result": "Local workplace is not initialized."}
                process = subprocess.Popen(
                    [self.shell, shell_flag, self.rewrite_command(command)],
                    cwd=self.local_workplace,
                    env=environment,
                    stdin=None if self._inherit_stdin else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    bufsize=0,
                    start_new_session=os.name == "posix",
                )
                self._active.add(process)
            try:
                return self._collect_output(process, seconds, stream_callback)
            except BaseException:
                _kill_process_group(process)
                process.wait()
                raise
            finally:
                with self._lock:
                    self._active.discard(process)
        except (OSError, ValueError) as exc:
            return {"status": -1, "result": f"Error running local command: {exc}"}

    @staticmethod
    def _collect_output(
        process: subprocess.Popen[bytes], seconds: float, stream_callback: Optional[Callable[[str], None]]
    ) -> CommandResult:
        deadline = time.monotonic() + seconds
        output: list[str] = []
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def capture(data: bytes, *, final: bool = False) -> None:
            chunk = decoder.decode(data, final=final)
            if chunk:
                output.append(chunk)
                if stream_callback is not None:
                    stream_callback(chunk)

        assert process.stdout is not None
        with process.stdout as pipe, _output_reader(pipe) as read:
            try:
                while (remaining := deadline - time.monotonic()) > 0:
                    if not (data := read(remaining)):
                        status = process.wait(timeout=max(0, deadline - time.monotonic()))
                        capture(b"", final=True)
                        return {"status": status, "result": "".join(output)}
                    capture(data)
            except (TimeoutError, subprocess.TimeoutExpired):
                pass

            _kill_process_group(process)
            process.wait()
            # Drain buffered bytes, even if an independent writer still holds the pipe open.
            drain_deadline = time.monotonic() + 0.25
            try:
                while (remaining := drain_deadline - time.monotonic()) > 0 and (data := read(remaining)):
                    capture(data)
            except TimeoutError:
                pass
            capture(b"", final=True)
        output.append(f"\nCommand timed out after {seconds:g} seconds.")
        return {"status": TIMEOUT_EXIT_CODE, "result": "".join(output)}


def is_docker_available(timeout: float = 5.0) -> tuple[bool, str]:
    """Check Docker without including arbitrary CLI output in diagnostics."""
    if shutil.which("docker") is None:
        return False, "Docker CLI was not found."
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"], capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError:
        return False, "Docker CLI was not found."
    except subprocess.TimeoutExpired:
        return False, "Docker daemon check timed out."
    except OSError:
        return False, "Docker CLI could not be executed."
    if result.returncode != 0:
        return False, "Docker daemon is unavailable. Check that it is running and accessible."
    return True, "Docker daemon is reachable."


def create_execution_env(
    config: LocalSandboxConfig | DockerConfig | dict[str, Any], mode: Optional[str] = None
) -> LocalSandbox | DockerEnv:
    """Select the configured command backend without starting it."""
    configured_mode = resolve_execution_mode(mode)
    if configured_mode == "auto":
        available, detail = is_docker_available()
        if not available:
            logger.warning("%s Falling back to local execution.", detail)
        configured_mode = "docker" if available else "local"
    if configured_mode == "local":
        return LocalSandbox(config)

    from research_agent.inno.environment.docker_env import DockerConfig, DockerEnv

    if isinstance(config, LocalSandboxConfig):
        config = DockerConfig(
            container_name=config.container_name or config.workplace_name,
            communication_port=12345 if config.communication_port is None else config.communication_port,
            workplace_name=config.workplace_name,
            local_root=config.local_root,
            setup_package=config.setup_package,
            test_pull_name=config.test_pull_name,
            task_name=config.task_name,
            git_clone=config.git_clone,
        )
    return DockerEnv(config)


def summarize_sandbox_config(
    mode: Optional[str] = None, check_docker: bool = False, *, env: Mapping[str, str] | None = None,
) -> dict[str, str | bool]:
    """Report backend selection, leaving auto unresolved unless a Docker check is requested."""
    env = os.environ if env is None else env
    configured_mode = resolve_execution_mode(mode, env=env)
    summary: dict[str, str | bool] = {
        "configured_mode": configured_mode,
        "effective_mode": configured_mode,
        "local_python": env.get("LOCAL_PYTHON") or sys.executable,
    }
    if check_docker:
        available, detail = is_docker_available()
        summary.update(docker_available=available, docker_detail=detail)
        if configured_mode == "auto":
            summary["effective_mode"] = "docker" if available else "local"
    return summary

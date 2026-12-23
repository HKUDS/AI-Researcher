import json
import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from functools import wraps
from inspect import signature
from typing import TYPE_CHECKING, Optional

from research_agent.constant import (
    AI_USER,
    BASE_IMAGES,
    COMMAND_TIMEOUT,
    GITHUB_AI_TOKEN,
    GPUS,
    PLATFORM,
    command_timeout,
)

if TYPE_CHECKING:
    from research_agent.inno.environment.local_sandbox import LocalSandbox


_DOCKER_HINT = "Install and start Docker, or use EXECUTION_MODE=local (--execution_mode local)."


def sanitize_container_name(name: str) -> str:
    """Convert a task or model identifier to a valid Docker container name."""
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]+", "_", name).lstrip("_.-")
    return sanitized or "researcher"


def _run_docker(args: list[str], action: str) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise RuntimeError(f"Docker CLI was not found. {_DOCKER_HINT}") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to {action}: {exc}. {_DOCKER_HINT}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"Failed to {action}: {result.stderr.strip()}. {_DOCKER_HINT}")
    return result


def _list_containers(container_name: str, *, include_stopped: bool, output_format: str) -> list[str]:
    args = ["ps", "-a"] if include_stopped else ["ps"]
    args += ["--filter", f"name=^{re.escape(container_name)}$", "--format", output_format]
    return _run_docker(args, "list Docker containers").stdout.splitlines()


@dataclass
class DockerConfig:
    container_name: str
    workplace_name: str
    communication_port: int
    test_pull_name: str = "main"
    task_name: Optional[str] = None
    git_clone: bool = False
    setup_package: Optional[str] = None
    local_root: str = field(default_factory=os.getcwd)


class DockerEnv:
    mode = "docker"

    def __init__(self, config: DockerConfig | dict):
        if isinstance(config, dict):
            config = DockerConfig(**config)
        self.workplace_name = config.workplace_name
        self.local_workplace = os.path.join(config.local_root, config.workplace_name)
        self.docker_workplace = f"/{config.workplace_name}"
        self.container_name = sanitize_container_name(config.container_name)
        self.test_pull_name = config.test_pull_name
        self.task_name = config.task_name
        self.git_clone = config.git_clone
        self.setup_package = config.setup_package
        self.communication_port = config.communication_port

    def init_container(self):
        exists = check_container_exist(self.container_name)
        os.makedirs(self.local_workplace, exist_ok=True)

        if self.setup_package is not None:
            subprocess.run(["tar", "-xzvf", f"packages/{self.setup_package}.tar.gz", "-C", self.local_workplace])
        if self.git_clone:
            self._prepare_repository()

        if exists:
            if check_container_running(self.container_name):
                if ports := check_container_ports(self.container_name):
                    self.communication_port = ports[0]
                print(f"Container '{self.container_name}' is already running. Skipping creation.")
                return
            _run_docker(["start", self.container_name], f"start container '{self.container_name}'")
        else:
            platform_cmd = ["--platform", PLATFORM] if PLATFORM else []
            gpu_cmd = ["--gpus", GPUS] if GPUS else []
            _run_docker(
                [
                    "run", "-d", "--userns=host", *platform_cmd, *gpu_cmd, "--name", self.container_name,
                    "--user", "root", "-v", f"{self.local_workplace}:{self.docker_workplace}",
                    "-w", self.docker_workplace, "-p", f"{self.communication_port}:8000",
                    "--restart", "unless-stopped", BASE_IMAGES,
                ],
                f"start container '{self.container_name}'",
            )

        self.wait_for_container_ready(timeout=60)
        print(f"Container '{self.container_name}' has been started.")

    def _prepare_repository(self):
        repo = os.path.join(self.local_workplace, "metachain")
        if not os.path.exists(repo):
            result = subprocess.run(
                [
                    "git", "clone", "-b", self.test_pull_name,
                    f"https://{AI_USER}:{GITHUB_AI_TOKEN}@github.com/tjb-tech/metachain.git",
                ],
                cwd=self.local_workplace,
                capture_output=True,
            )
            if result.returncode != 0:
                raise RuntimeError("Failed to clone the repository. Please check your internet connection and try again.")

        branch = f"{self.test_pull_name}_{self.task_name}"
        result = subprocess.run(["git", "checkout", "-b", branch], cwd=repo, capture_output=True, text=True)
        if result.returncode != 0:
            result = subprocess.run(["git", "checkout", branch], cwd=repo, capture_output=True, text=True)
            if result.returncode != 0:
                raise RuntimeError(f"Failed to switch to new branch. Error: {result.stderr}")
        print(f"Successfully switched to branch: {branch}")

    def wait_for_container_ready(self, timeout=30):
        """Wait for the container and command server to become ready."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            state = _run_docker(
                ["inspect", "--format", "{{.State.Running}}", self.container_name],
                f"inspect container '{self.container_name}'",
            )
            if state.stdout.strip().lower() == "true":
                if ports := check_container_ports(self.container_name):
                    self.communication_port = ports[0]
                    if "tcp_server.py" in self.run_command("ps aux", timeout=2)["result"]:
                        return True
            time.sleep(1)
        raise TimeoutError(f"Container {self.container_name} failed to start within {timeout} seconds")

    def stop_container(self):
        _run_docker(["stop", self.container_name], f"stop container '{self.container_name}'")

    def remove_container(self, force: bool = False):
        args = ["rm", "--force"] if force else ["rm"]
        _run_docker([*args, self.container_name], f"remove container '{self.container_name}'")

    def __enter__(self):
        self.init_container()
        return self

    def __exit__(self, *_exc):
        self.stop_container()

    def healthcheck(self) -> dict:
        try:
            running = check_container_running(self.container_name)
        except RuntimeError:
            running = False
        return {
            "mode": self.mode,
            "ready": running,
            "container_name": self.container_name,
            "communication_port": self.communication_port,
        }

    def run_command(self, command, stream_callback=None, timeout=None):
        """Run a command over TCP, optionally streaming text chunks to a callback."""
        seconds = COMMAND_TIMEOUT if timeout is None else command_timeout(timeout)
        socket_timeout = seconds + 5
        deadline = time.monotonic() + socket_timeout
        output = []
        payload = command.encode()
        header = f"# ai-researcher-command {seconds} {len(payload)}\n".encode()
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as conn:
                conn.settimeout(min(5, socket_timeout))
                conn.connect(("localhost", self.communication_port))
                conn.settimeout(socket_timeout)
                conn.sendall(header + payload)
                conn.shutdown(socket.SHUT_WR)

                pending = b""
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise socket.timeout
                    conn.settimeout(remaining)
                    chunk = conn.recv(4096)
                    lines = (pending + chunk).split(b"\n")
                    pending = lines.pop()
                    if not chunk:
                        # The legacy standalone server returns one unframed JSON object.
                        lines.append(pending)
                    for line in lines:
                        if not line:
                            continue
                        try:
                            response = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(response, dict):
                            continue
                        if response.get("type") == "chunk":
                            text = response["data"]
                            output.append(text)
                            if stream_callback:
                                stream_callback(text)
                        elif "status" in response and "result" in response:
                            return {"status": response["status"], "result": response["result"]}
                    if not chunk:
                        break
        except socket.timeout:
            return {
                "status": 124,
                "result": "".join(output) + f"\nCommand connection timed out after waiting up to {socket_timeout:g} seconds (command timeout {seconds:g} seconds).",
            }
        except OSError as exc:
            return {
                "status": -1,
                "result": f"Failed to connect to container '{self.container_name}' on localhost:{self.communication_port}: {exc}",
            }

        return {"status": -1, "result": "".join(output) + "\nConnection closed without final response"}


def with_env(env: "DockerEnv | LocalSandbox"):
    """Bind the execution environment and substitute workplace placeholders."""
    def decorator(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            return func(*args, env=env, **kwargs)

        func_signature = signature(func)
        wrapped.__signature__ = func_signature.replace(
            parameters=[param for param in func_signature.parameters.values() if param.name != "env"]
        )
        if func.__doc__:
            wrapped.__doc__ = re.sub(
                r"\{(docker_workplace|local_workplace)\}",
                lambda match: getattr(env, match[1]),
                func.__doc__,
            )
        return wrapped
    return decorator


def check_container_ports(container_name: str) -> tuple[int, int] | None:
    """Return the first published TCP port mapping for the exact container."""
    lines = _list_containers(container_name, include_stopped=True, output_format="{{.Names}}\t{{.Ports}}")
    for line in lines:
        name, _, ports = line.partition("\t")
        if name.strip() != container_name:
            continue
        for mapping in ports.split(","):
            host, separator, target = mapping.strip().partition("->")
            container_port, _, protocol = target.partition("/")
            host_port = host.rsplit(":", 1)[-1]
            if separator and protocol == "tcp" and host_port.isdecimal() and container_port.isdecimal():
                return int(host_port), int(container_port)
    return None


def check_container_exist(container_name: str) -> bool:
    lines = _list_containers(container_name, include_stopped=True, output_format="{{.Names}}")
    return container_name in [line.strip() for line in lines]


def check_container_running(container_name: str) -> bool:
    lines = _list_containers(container_name, include_stopped=False, output_format="{{.Names}}")
    return container_name in [line.strip() for line in lines]

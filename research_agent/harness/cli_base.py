"""Run external harnesses and normalize their streamed output."""

import json
import math
import os
import shutil
import signal
import subprocess
from abc import abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Queue
from tempfile import NamedTemporaryFile
from threading import Thread, Timer
from time import perf_counter
from typing import IO, Any

from research_agent.diagnostics import credential_pattern, redact
from research_agent.token_budget import BudgetExceededError, get_active_tracker

from .prompts import compose_system_prompt
from .protocol import (
    HarnessAdapter,
    HarnessCapabilities,
    HarnessConfig,
    HarnessEvent,
    HarnessEventCallback,
    HarnessResult,
    HarnessTask,
    HarnessUnavailableError,
    HarnessUsage,
)


@dataclass
class CliStreamState:
    session_id: str | None = None
    text_chunks: list[str] = field(default_factory=list)
    final_text: str | None = None
    final_text_locked: bool = False
    usage: HarnessUsage | None = None
    error_message: str | None = None
    model: str | None = None
    tool_call_ids: set[str] = field(default_factory=set)

    @property
    def output_text(self) -> str:
        if self.final_text is not None:
            return self.final_text
        return "".join(self.text_chunks).rstrip("\r\n")


def _read_pipe(pipe: IO[str], name: str, queue: Queue[tuple[str, str | None]]) -> None:
    try:
        with pipe:
            for line in pipe:
                queue.put((name, line))
    finally:
        queue.put((name, None))


def _write_prompt(pipe: IO[str], prompt: str) -> None:
    try:
        with pipe:
            pipe.write(prompt)
    except BrokenPipeError:
        # A CLI may exit before consuming its prompt.
        pass


def _kill_process(process: subprocess.Popen[str]) -> None:
    try:
        if os.name == "posix":
            # The group can still hold the pipes after its leader exits.
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


def _stream_process(
    process: subprocess.Popen[str],
    prompt: str | None,
    timeout: float | None,
    on_stdout: Callable[[str], None],
) -> tuple[int, bool, str]:
    queue: Queue[tuple[str, str | None]] = Queue()
    assert process.stdout is not None and process.stderr is not None
    readers = [
        Thread(target=_read_pipe, args=(pipe, name, queue), daemon=True)
        for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr))
    ]
    writer = (
        Thread(target=_write_prompt, args=(process.stdin, prompt), daemon=True)
        if process.stdin is not None and prompt is not None
        else None
    )
    expired = False

    def expire() -> None:
        nonlocal expired
        expired = True
        _kill_process(process)
        queue.put(("timeout", None))

    timer = Timer(timeout, expire) if timeout is not None else None
    if timer is not None:
        timer.daemon = True
        timer.start()
    stderr = []
    try:
        for reader in readers:
            reader.start()
        if writer is not None:
            writer.start()
        open_pipes = len(readers)
        drain_deadline = None
        while open_pipes:
            remaining = (
                None if drain_deadline is None else drain_deadline - perf_counter()
            )
            if remaining is not None and remaining <= 0:
                break
            try:
                stream, line = queue.get(timeout=remaining)
            except Empty:
                break
            if stream == "timeout":
                # Give the readers time to deliver buffered lines after the kill.
                # A detached descendant may still hold a pipe open.
                drain_deadline = perf_counter() + 0.5
            elif line is None:
                open_pipes -= 1
            elif stream == "stdout":
                on_stdout(line)
            else:
                stderr.append(line)
        exit_code = process.wait()
    except BaseException:
        _kill_process(process)
        process.wait()
        raise
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()
        # Workers own their pipe handles. Avoid blocking on a pipe still held
        # by an escaped descendant, including on platforms without killpg.
        for thread in (*readers, writer):
            if thread is not None and thread.ident is not None:
                thread.join(timeout=0.05)
    return exit_code, expired, "".join(stderr).strip()


def _find_artifacts(working_dir: Path, patterns: tuple[str, ...]) -> list[str]:
    found = {}
    for pattern in patterns:
        path = Path(pattern)
        if path.is_absolute():
            if not path.is_relative_to(working_dir):
                continue
            path = path.relative_to(working_dir)
        if not path.parts or path.anchor or ".." in path.parts:
            continue
        try:
            matches = sorted(working_dir.glob(str(path)))
        except (ValueError, OSError):
            # A malformed glob cannot prevent reporting the CLI result.
            continue
        for candidate in matches:
            try:
                if (
                    candidate.resolve().is_relative_to(working_dir)
                    and candidate.is_file()
                ):
                    found[candidate.relative_to(working_dir).as_posix()] = None
            except (OSError, RuntimeError):
                continue
    return list(found)


def as_object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def as_text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _count(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def token_count(value: Any) -> int:
    return _count(value) or 0


def _cost(value: Any) -> float | None:
    if type(value) in (int, float):
        try:
            if value >= 0 and math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


class CliHarnessAdapter(HarnessAdapter):
    """Base adapter for a CLI that emits one event per stdout line."""

    binary_candidates: tuple[str, ...] = ()
    install_hint: str = ""
    uses_mcp_config_file = False
    capabilities = HarnessCapabilities(
        supports_streaming=True,
        supports_mcp=True,
        supports_skills=True,
        supports_resume=True,
        supports_token_usage=True,
    )

    def __init__(self, config: HarnessConfig | None = None) -> None:
        self.config = config if config is not None else HarnessConfig(harness=self.name)

    def resolve_binary(self, env: Mapping[str, str] | None = None) -> str | None:
        settings = os.environ if env is None else env
        path = self.config.env_overrides.get("PATH", settings.get("PATH", os.defpath))
        for candidate in (self.config.binary, *self.binary_candidates):
            if candidate and (
                binary := shutil.which(os.path.expanduser(candidate), path=path)
            ):
                return os.path.abspath(binary)
        return None

    def _missing_binary_detail(self) -> str:
        return (
            f"CLI binary not found ({', '.join(self.binary_candidates)}). {self.install_hint}"
        ).rstrip()

    def is_available(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        if binary := self.resolve_binary(env):
            credentials = credential_pattern(
                os.environ if env is None else env, self.config.env_overrides
            )
            return True, redact(f"CLI binary '{Path(binary).name}' ready", credentials)
        return False, self._missing_binary_detail()

    def compose_system_prompt(self, task: HarnessTask) -> str | None:
        return compose_system_prompt(task.system_prompt, self.config.skill_paths)

    def compose_full_prompt(self, task: HarnessTask) -> str:
        system_prompt = self.compose_system_prompt(task)
        return f"{system_prompt}\n\n{task.prompt}" if system_prompt else task.prompt

    def write_temp_mcp_config(
        self, mcp_servers: Mapping[str, Mapping[str, Any]]
    ) -> Path | None:
        """Write a private MCP config that the caller must remove after use."""
        if not mcp_servers:
            return None
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", delete=False
        ) as file:
            path = Path(file.name)
            try:
                json.dump(
                    {
                        "mcpServers": {
                            name: dict(server) for name, server in mcp_servers.items()
                        }
                    },
                    file,
                    allow_nan=False,
                    default=_json_path,
                )
                file.flush()
            except BaseException:
                file.close()
                path.unlink(missing_ok=True)
                raise
        return path

    @abstractmethod
    def build_command(
        self,
        task: HarnessTask,
        *,
        binary: str,
        working_dir: Path,
        mcp_config_path: Path | None,
    ) -> tuple[list[str], str | None]:
        """Return argv and the optional prompt to write to stdin."""

    @abstractmethod
    def parse_output_line(self, line: str, state: CliStreamState) -> list[HarnessEvent]:
        """Update state and return the normalized events from this line."""

    def decode_line(
        self, line: str, state: CliStreamState
    ) -> tuple[dict[str, Any], list[HarnessEvent]]:
        try:
            decoded = json.loads(line)
        except ValueError:
            decoded = None
        if isinstance(decoded, dict):
            return decoded, []
        text = line.rstrip("\r\n")
        if text.strip():
            state.final_text = None
            state.text_chunks.append(line)
            return {}, [HarnessEvent("text", self.name, content=text)]
        if state.text_chunks:
            state.text_chunks.append(line)
        return {}, []

    def text_event(self, state: CliStreamState, text: str) -> list[HarnessEvent]:
        if not text:
            return []
        state.final_text = None
        state.text_chunks.append(text)
        return [HarnessEvent("text", self.name, content=text)]

    def error_event(self, state: CliStreamState, message: Any) -> list[HarnessEvent]:
        if isinstance(message, dict):
            message = message.get("message")
        if isinstance(message, list):
            message = "\n".join(filter(None, map(as_text, message)))
        state.error_message = as_text(message) or "Harness reported an error."
        return [HarnessEvent("error", self.name, content=state.error_message)]

    def usage_event(
        self,
        state: CliStreamState,
        usage: Any,
        *,
        cost: Any = None,
        accumulate: bool = False,
    ) -> list[HarnessEvent]:
        usage = as_object(usage)
        prompt = _count(usage.get("prompt_tokens", usage.get("input_tokens")))
        completion = _count(usage.get("completion_tokens", usage.get("output_tokens")))
        total = _count(usage.get("total_tokens"))
        cached = _count(
            usage.get(
                "cached_prompt_tokens",
                usage.get("cached_input_tokens", usage.get("cache_read_input_tokens")),
            )
        )
        cost_usd = _cost(cost)
        if cost_usd is None:
            cost_usd = _cost(usage.get("cost_usd"))
        if all(
            value is None for value in (prompt, completion, total, cached, cost_usd)
        ):
            return []
        if prompt is None:
            prompt = max(cached or 0, (total or 0) - (completion or 0))
        if completion is None:
            completion = max(0, (total or 0) - prompt)
        current = HarnessUsage(
            prompt,
            completion,
            total if total is not None else prompt + completion,
            cached or 0,
            cost_usd,
            as_text(usage.get("model")) or state.model or self.config.model,
        )
        if accumulate and (previous := state.usage) is not None:
            current.prompt_tokens += previous.prompt_tokens
            current.completion_tokens += previous.completion_tokens
            current.total_tokens += previous.total_tokens
            current.cached_prompt_tokens += previous.cached_prompt_tokens
            if current.cost_usd is not None and previous.cost_usd is not None:
                current.cost_usd = _cost(current.cost_usd + previous.cost_usd)
            else:
                current.cost_usd = None
        state.usage = current
        return [HarnessEvent("usage", self.name, data=current.to_dict())]

    def run_task(
        self, task: HarnessTask, *, on_event: HarnessEventCallback | None = None
    ) -> HarnessResult:
        started = perf_counter()
        events: list[HarnessEvent] = []
        child_env = {
            **os.environ,
            **self.config.env_overrides,
            "AI_RESEARCHER_HARNESS": self.name,
            "AI_RESEARCHER_STAGE": task.stage,
        }
        credentials = credential_pattern(
            os.environ,
            self.config.env_overrides,
            *_mcp_credentials(self.config.mcp_servers),
        )

        def publish(event: HarnessEvent) -> None:
            if event.kind == "error":
                event.content = redact(event.content, credentials)
                event.data = redact(event.data, credentials)
            events.append(event)
            if on_event is not None:
                on_event(event)

        def emit(kind: str, content: str = "", **data: Any) -> None:
            publish(HarnessEvent(kind, self.name, content=content, data=data))

        emit("start", stage=task.stage)
        tracker = get_active_tracker()
        mcp_config_path = None
        try:
            if tracker is not None:
                tracker.check_budget()
            binary = self.resolve_binary(child_env)
            if binary is None:
                error = f"Harness {self.name!r} is unavailable. {self._missing_binary_detail()}"
                emit("error", error)
                raise HarnessUnavailableError(error)
            working_dir = (
                (task.working_dir or self.config.workplace or Path.cwd())
                .expanduser()
                .resolve()
            )
            state = CliStreamState(session_id=task.resume_session_id)
            if self.uses_mcp_config_file:
                mcp_config_path = self.write_temp_mcp_config(self.config.mcp_servers)
            argv, prompt = self.build_command(
                task,
                binary=binary,
                working_dir=working_dir,
                mcp_config_path=mcp_config_path,
            )
            timeout = task.timeout_seconds
            if timeout is None:
                timeout = self.config.timeout_seconds

            def consume(line: str) -> None:
                for event in self.parse_output_line(line, state):
                    publish(event)

            try:
                process = subprocess.Popen(
                    argv,
                    cwd=str(working_dir),
                    stdin=subprocess.PIPE if prompt is not None else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=child_env,
                    start_new_session=os.name == "posix",
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError as error:
                # The filename in OSError may include the host path and argv.
                state.error_message = f"Could not start CLI '{Path(binary).name}': {error.strerror or type(error).__name__}"
                exit_code, timed_out, stderr = 1, False, ""
            else:
                exit_code, timed_out, stderr = _stream_process(
                    process, prompt, timeout, consume
                )

            if tracker is not None and (usage := state.usage) is not None:
                tracker.record_usage(
                    model=redact(usage.model or self.name, credentials),
                    source=self.name,
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    total_tokens=usage.total_tokens,
                    cached_prompt_tokens=usage.cached_prompt_tokens,
                    cost_usd=usage.cost_usd,
                )
        except BudgetExceededError as error:
            try:
                emit("error", str(error), exit_code=1)
            finally:
                raise error
        finally:
            if mcp_config_path is not None:
                mcp_config_path.unlink(missing_ok=True)

        metadata = {"stderr": redact(stderr, credentials)} if stderr else {}
        status = "completed"
        message = state.error_message
        if timed_out:
            status, exit_code = "timeout", 124
            message = f"Harness timed out after {timeout:g} seconds."
        elif exit_code or message:
            status = "failed"
            message = message or stderr or f"Harness exited with code {exit_code}."
        artifacts = _find_artifacts(working_dir, task.expected_artifacts)
        if message:
            metadata["error"] = redact(message, credentials)
            emit("error", message, exit_code=exit_code)
        else:
            emit("complete", exit_code=exit_code)
        return HarnessResult(
            self.name,
            status,
            state.output_text,
            exit_code=exit_code,
            session_id=state.session_id,
            duration_seconds=perf_counter() - started,
            usage=state.usage,
            events=events,
            artifacts=artifacts,
            metadata=metadata,
        )


def _json_path(value: Any) -> str:
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Unsupported MCP config value: {type(value).__name__}.")


def _mcp_credentials(
    servers: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, str]]:
    layers = []
    for server in servers.values():
        layers.append(
            {
                key: value
                for key, value in as_object(server.get("env")).items()
                if isinstance(value, str)
            }
        )
        for value in as_object(server.get("headers")).values():
            if isinstance(value, str):
                layers.extend(
                    ({"TOKEN": value}, {"TOKEN": value.removeprefix("Bearer ")})
                )
    return layers

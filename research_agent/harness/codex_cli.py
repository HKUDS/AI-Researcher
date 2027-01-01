"""Adapter for the Codex exec JSONL protocol."""

import json
import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePath
from typing import Any

from .cli_base import CliHarnessAdapter, CliStreamState, as_object, as_text
from .protocol import HARNESS_BINARIES, HarnessEvent, HarnessTask

_SANDBOX_FLAGS = (
    "-s",
    "--sandbox",
    "--approve-for-me",
    "--full-auto",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
)
_APPROVAL_FLAGS = (
    "-a",
    "--ask-for-approval",
    "--approve-for-me",
    "--full-auto",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
)


def _has_flag(args: Sequence[str], *flags: str) -> bool:
    for arg in args:
        for flag in flags:
            if arg == flag or (flag.startswith("--") and arg.startswith(f"{flag}=")):
                return True
    return False


def _has_config_key(args: Sequence[str], *keys: str) -> bool:
    pattern = re.compile(
        r"^\s*(?:" + "|".join(map(re.escape, keys)) + r")\s*="
    )
    for index, arg in enumerate(args):
        value: str | None = None
        if arg in ("-c", "--config") and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--config="):
            value = arg.split("=", 1)[1]
        if value is not None and pattern.match(value):
            return True
    return False


def _toml_value(value: Any) -> str:
    if isinstance(value, (str, PurePath)):
        return json.dumps(str(value), ensure_ascii=False).replace("\x7f", r"\u007f")
    if isinstance(value, bool):
        return str(value).lower()
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return repr(value)
    if isinstance(value, (tuple, list)):
        return "[" + ", ".join(map(_toml_value, value)) + "]"
    if isinstance(value, Mapping):
        fields = (
            f"{_toml_value(key)} = {_toml_value(item)}" for key, item in value.items()
        )
        return "{ " + ", ".join(fields) + " }"
    raise TypeError(f"Unsupported Codex MCP config value: {type(value).__name__}.")


class CodexCliHarness(CliHarnessAdapter):
    name = "codex"
    description = "Codex CLI"
    binary_candidates = HARNESS_BINARIES[name]
    install_hint = (
        "Install Codex CLI (`npm i -g @openai/codex`) and ensure 'codex' is on PATH."
    )

    def build_command(
        self,
        task: HarnessTask,
        *,
        binary: str,
        working_dir: Path,
        mcp_config_path: Path | None,
    ) -> tuple[list[str], str]:
        argv = [binary, "exec"]
        if task.resume_session_id:
            argv.extend(("resume", task.resume_session_id))
        argv.append("--json")
        extra = self.config.extra_args
        if not _has_flag(extra, "--skip-git-repo-check"):
            argv.append("--skip-git-repo-check")
        if self.config.model:
            argv.extend(("-m", self.config.model))
        if not task.resume_session_id:
            argv.extend(("-C", str(working_dir)))
            if not _has_flag(extra, *_SANDBOX_FLAGS) and not _has_config_key(
                extra, "sandbox_mode"
            ):
                argv.extend(("-s", "workspace-write"))
        if not _has_flag(extra, *_APPROVAL_FLAGS) and not _has_config_key(
            extra, "approvals_reviewer", "approval_policy"
        ):
            argv.extend(("-c", 'approvals_reviewer="auto_review"'))
        for name, server in self.config.mcp_servers.items():
            if not name or "." in name or "=" in name or name != name.strip():
                argv.extend(("-c", f"mcp_servers={_toml_value({name: server})}"))
            else:
                argv.extend(("-c", f"mcp_servers.{name}={_toml_value(server)}"))
        return [*argv, *extra, "-"], self.compose_full_prompt(task)

    def parse_output_line(self, line: str, state: CliStreamState) -> list[HarnessEvent]:
        payload, events = self.decode_line(line, state)
        kind = payload.get("type")
        if kind == "thread.started":
            state.session_id = as_text(payload.get("thread_id")) or state.session_id
        elif kind in ("item.started", "item.completed"):
            item = as_object(payload.get("item"))
            item_type = item.get("type")
            if item_type == "agent_message" and kind == "item.completed":
                text = as_text(item.get("text"))
                phase = as_text(item.get("phase"))
                previous_final = state.final_text
                events.extend(self.text_event(state, text))
                if text:
                    if phase == "final_answer":
                        state.final_text = text
                        state.final_text_locked = True
                    elif phase != "commentary" or not state.final_text_locked:
                        state.final_text = text
                    else:
                        state.final_text = previous_final
            elif item_type in ("command_execution", "mcp_tool_call", "tool_call"):
                call_id = as_text(item.get("id")) or item_type
                if call_id not in state.tool_call_ids:
                    events.append(HarnessEvent("tool_call", self.name, data=item))
                if kind == "item.started":
                    state.tool_call_ids.add(call_id)
                else:
                    state.tool_call_ids.discard(call_id)
                    events.append(HarnessEvent("tool_result", self.name, data=item))
        elif kind == "turn.completed":
            events.extend(
                self.usage_event(
                    state,
                    payload.get("usage"),
                    cost=payload.get("cost_usd"),
                    accumulate=True,
                )
            )
        elif kind in ("turn.failed", "error"):
            events.extend(
                self.error_event(state, payload.get("error") or payload.get("message"))
            )
        return events

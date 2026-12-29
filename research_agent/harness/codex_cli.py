"""Adapter for the Codex exec JSONL protocol."""

import json
import math
from collections.abc import Mapping
from pathlib import Path, PurePath
from typing import Any

from .cli_base import CliHarnessAdapter, CliStreamState, as_object, as_text
from .protocol import HARNESS_BINARIES, HarnessEvent, HarnessTask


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
        if self.config.model:
            argv.extend(("-m", self.config.model))
        if not task.resume_session_id:
            argv.extend(("-C", str(working_dir)))
        for name, server in self.config.mcp_servers.items():
            if not name or "." in name or "=" in name or name != name.strip():
                argv.extend(("-c", f"mcp_servers={_toml_value({name: server})}"))
            else:
                argv.extend(("-c", f"mcp_servers.{name}={_toml_value(server)}"))
        return [*argv, *self.config.extra_args, "-"], self.compose_full_prompt(task)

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
                events.extend(self.text_event(state, text))
                if text:
                    state.final_text = text
            elif item_type in ("command_execution", "mcp_tool_call"):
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

"""Adapter for Pi Coding Agent's JSON mode."""

from dataclasses import replace
from pathlib import Path
from typing import Any

from .cli_base import CliHarnessAdapter, CliStreamState, as_object, as_text, token_count
from .protocol import HARNESS_BINARIES, HarnessEvent, HarnessTask


def _message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return "".join(
            as_text(block.get("text"))
            for block in map(as_object, content)
            if block.get("type") == "text"
        )
    return as_text(content)


class PiAgentHarness(CliHarnessAdapter):
    name = "pi"
    description = "Pi Coding Agent CLI"
    binary_candidates = HARNESS_BINARIES[name]
    install_hint = "Install Pi Coding Agent (`npm i -g @mariozechner/pi-coding-agent`) and ensure 'pi' is on PATH."
    capabilities = replace(CliHarnessAdapter.capabilities, supports_mcp=False)

    def build_command(
        self,
        task: HarnessTask,
        *,
        binary: str,
        working_dir: Path,
        mcp_config_path: Path | None,
    ) -> tuple[list[str], str]:
        argv = [binary, "--mode", "json", "-p"]
        for flag, value in (
            ("--model", self.config.model),
            ("--provider", self.config.provider),
            ("--session", task.resume_session_id),
        ):
            if value:
                argv.extend((flag, value))
        for path in self.config.skill_paths:
            path = path.expanduser().absolute()
            if path.exists():
                argv.extend(("--skill", str(path)))
        # Pi loads its MCP configuration through the CLI's native settings.
        prompt = (
            f"{task.system_prompt}\n\n{task.prompt}"
            if task.system_prompt
            else task.prompt
        )
        return [*argv, *self.config.extra_args], prompt

    def _usage_events(
        self, state: CliStreamState, value: Any, *, accumulate: bool
    ) -> list[HarnessEvent]:
        usage = as_object(value)
        if "input" in usage:
            cached = token_count(usage.get("cacheRead"))
            usage = {
                **usage,
                "prompt_tokens": token_count(usage.get("input"))
                + cached
                + token_count(usage.get("cacheWrite")),
                "completion_tokens": usage.get("output"),
                "total_tokens": usage.get("totalTokens"),
                "cached_prompt_tokens": cached,
            }
        return self.usage_event(
            state,
            usage,
            cost=as_object(usage.get("cost")).get("total"),
            accumulate=accumulate,
        )

    def parse_output_line(self, line: str, state: CliStreamState) -> list[HarnessEvent]:
        payload, events = self.decode_line(line, state)
        kind = payload.get("type")
        if kind in ("session", "session_start"):
            state.session_id = (
                as_text(payload.get("session_id") or payload.get("id"))
                or state.session_id
            )
        elif kind in ("text_delta", "message_update", "assistant_message"):
            delta = as_object(payload.get("assistantMessageEvent"))
            message = as_object(payload.get("message"))
            if delta and delta.get("type") != "text_delta":
                return events
            text = as_text((delta or payload).get("delta") or payload.get("text"))
            events.extend(
                self.text_event(state, text or _message_text(message or payload))
            )
        elif kind in ("tool_execution_start", "tool_execution_end"):
            event_kind = (
                "tool_call" if kind == "tool_execution_start" else "tool_result"
            )
            events.append(HarnessEvent(event_kind, self.name, data=payload))
        elif kind in ("turn_end", "agent_end"):
            message = as_object(payload.get("message"))
            state.model = (
                as_text(message.get("model") or payload.get("model")) or state.model
            )
            output = payload.get("output", _message_text(message))
            if isinstance(output, str) and output:
                if not state.text_chunks:
                    events.extend(self.text_event(state, output))
                state.final_text = output
            if kind == "turn_end":
                events.extend(
                    self._usage_events(
                        state,
                        payload.get("usage") or message.get("usage"),
                        accumulate=True,
                    )
                )
            elif payload.get("usage"):
                events.extend(
                    self._usage_events(state, payload["usage"], accumulate=False)
                )
            elif state.usage is None and isinstance(
                messages := payload.get("messages"), list
            ):
                for assistant in map(as_object, messages):
                    if assistant.get("role") == "assistant":
                        state.model = as_text(assistant.get("model")) or state.model
                        events.extend(
                            self._usage_events(
                                state, assistant.get("usage"), accumulate=True
                            )
                        )
            if message.get("stopReason") in ("error", "aborted"):
                events.extend(self.error_event(state, message.get("errorMessage")))
        elif kind == "error":
            events.extend(
                self.error_event(state, payload.get("error") or payload.get("message"))
            )
        return events

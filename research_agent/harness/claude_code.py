"""Adapter for Claude Code's stream-json output."""

from pathlib import Path

from .cli_base import CliHarnessAdapter, CliStreamState, as_object, as_text, token_count
from .protocol import HARNESS_BINARIES, HarnessEvent, HarnessTask


class ClaudeCodeHarness(CliHarnessAdapter):
    name = "claude-code"
    description = "Claude Code CLI"
    binary_candidates = HARNESS_BINARIES[name]
    install_hint = "Install Claude Code CLI and ensure 'claude' is on PATH."
    uses_mcp_config_file = True

    def build_command(
        self,
        task: HarnessTask,
        *,
        binary: str,
        working_dir: Path,
        mcp_config_path: Path | None,
    ) -> tuple[list[str], str]:
        argv = [binary, "-p", "--output-format", "stream-json", "--verbose"]
        for flag, value in (
            ("--model", self.config.model),
            ("--max-turns", self.config.max_turns),
            ("--append-system-prompt", self.compose_system_prompt(task)),
            ("--mcp-config", mcp_config_path),
            ("--resume", task.resume_session_id),
        ):
            if value is not None:
                argv.extend((flag, str(value)))
        return [*argv, *self.config.extra_args], task.prompt

    def parse_output_line(self, line: str, state: CliStreamState) -> list[HarnessEvent]:
        payload, events = self.decode_line(line, state)
        kind = payload.get("type")
        if kind in ("system", "result"):
            state.session_id = as_text(payload.get("session_id")) or state.session_id
            state.model = as_text(payload.get("model")) or state.model
        if kind in ("assistant", "user"):
            message = as_object(payload.get("message"))
            if kind == "assistant":
                state.model = as_text(message.get("model")) or state.model
            blocks = message.get("content")
            for value in blocks if isinstance(blocks, list) else ():
                block = as_object(value)
                block_type = block.get("type")
                if kind == "assistant" and block_type == "text":
                    events.extend(self.text_event(state, as_text(block.get("text"))))
                elif kind == "assistant" and block_type == "tool_use":
                    events.append(HarnessEvent("tool_call", self.name, data=block))
                elif kind == "user" and block_type == "tool_result":
                    events.append(HarnessEvent("tool_result", self.name, data=block))
        elif kind == "result":
            result = payload.get("result")
            if not payload.get("is_error") and isinstance(result, str):
                if not state.text_chunks:
                    events.extend(self.text_event(state, result))
                state.final_text = result
            usage = as_object(payload.get("usage"))
            if usage:
                # Claude reports uncached, cache-write and cache-read inputs separately.
                cached = token_count(usage.get("cache_read_input_tokens"))
                usage = {
                    **usage,
                    "prompt_tokens": token_count(usage.get("input_tokens"))
                    + cached
                    + token_count(usage.get("cache_creation_input_tokens")),
                    "cached_prompt_tokens": cached,
                }
            events.extend(
                self.usage_event(state, usage, cost=payload.get("total_cost_usd"))
            )
            if payload.get("is_error"):
                events.extend(self.error_event(state, result or payload.get("errors")))
        return events

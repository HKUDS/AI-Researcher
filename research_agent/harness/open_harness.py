"""Adapter for OpenHarness-compatible stream-json events."""

from pathlib import Path

from .cli_base import CliHarnessAdapter, CliStreamState, as_object, as_text
from .protocol import HARNESS_BINARIES, HarnessEvent, HarnessTask


class OpenHarnessAdapter(CliHarnessAdapter):
    name = "openharness"
    description = "OpenHarness CLI"
    binary_candidates = HARNESS_BINARIES[name]
    install_hint = "Install HKUDS OpenHarness and ensure 'openharness' is on PATH."
    uses_mcp_config_file = True

    def build_command(
        self,
        task: HarnessTask,
        *,
        binary: str,
        working_dir: Path,
        mcp_config_path: Path | None,
    ) -> tuple[list[str], str]:
        argv = [binary, "run", "--output-format", "stream-json"]
        for flag, value in (
            ("--model", self.config.model),
            ("--cwd", working_dir),
            ("--max-turns", self.config.max_turns),
            ("--mcp-config", mcp_config_path),
            ("--resume", task.resume_session_id),
        ):
            if value is not None:
                argv.extend((flag, str(value)))
        return [*argv, *self.config.extra_args], self.compose_full_prompt(task)

    def parse_output_line(self, line: str, state: CliStreamState) -> list[HarnessEvent]:
        payload, events = self.decode_line(line, state)
        kind = payload.get("type") or payload.get("kind")
        data = as_object(payload.get("data"))
        payload = {**data, **payload}
        state.session_id = as_text(payload.get("session_id")) or state.session_id
        if kind in ("session", "session_id"):
            state.session_id = as_text(payload.get("id")) or state.session_id
        elif kind in ("text", "assistant"):
            text = as_text(payload.get("text") or payload.get("content"))
            events.extend(self.text_event(state, text))
        elif kind in ("tool_call", "tool_result"):
            events.append(HarnessEvent(kind, self.name, data=data or payload))
        elif kind in ("usage", "result"):
            usage = payload.get("usage") or (payload if kind == "usage" else None)
            state.model = as_text(payload.get("model")) or state.model
            events.extend(self.usage_event(state, usage, cost=payload.get("cost_usd")))
            if kind == "result":
                result = payload.get(
                    "result", payload.get("output_text", payload.get("output"))
                )
                if payload.get("is_error"):
                    events.extend(
                        self.error_event(state, payload.get("error") or result)
                    )
                elif isinstance(result, str):
                    if not state.text_chunks:
                        events.extend(self.text_event(state, result))
                    state.final_text = result
        elif kind == "error":
            events.extend(
                self.error_event(
                    state,
                    payload.get("error")
                    or payload.get("message")
                    or payload.get("content"),
                )
            )
        return events

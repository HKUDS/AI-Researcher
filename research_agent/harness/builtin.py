"""Adapter for the built-in research runtime."""

import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from time import perf_counter
from typing import Any

from research_agent.checkpoints import CheckpointError, get_active_journal
from research_agent.llm_config import DEFAULT_COMPLETION_MODEL, build_completion_kwargs
from research_agent.response_utils import first_completion_choice, response_field
from research_agent.token_budget import (
    BudgetExceededError,
    estimate_cost_usd,
    extract_usage,
    get_active_tracker,
)

from .prompts import compose_system_prompt
from .protocol import (
    DEFAULT_HARNESS,
    HarnessAdapter,
    HarnessCapabilities,
    HarnessConfig,
    HarnessEvent,
    HarnessEventCallback,
    HarnessResult,
    HarnessTask,
    HarnessUsage,
)


class BuiltinHarness(HarnessAdapter):
    """Run a LiteLLM completion or a supplied stage runner."""

    name = DEFAULT_HARNESS
    description = "Built-in MetaChain / LiteLLM research runtime"
    capabilities = HarnessCapabilities(
        supports_skills=True,
        supports_token_usage=True,
        supports_docker=True,
    )

    def __init__(
        self,
        config: HarnessConfig | None = None,
        runner: Callable[[HarnessTask, HarnessConfig], Any] | None = None,
    ) -> None:
        self.config = config if config is not None else HarnessConfig()
        self._runner = runner

    def is_available(self, env: Mapping[str, str] | None = None) -> tuple[bool, str]:
        return True, "Built-in research runtime ready"

    def compose_system_prompt(self, task: HarnessTask) -> str | None:
        return compose_system_prompt(task.system_prompt, self.config.skill_paths)

    def _completion_result(
        self, response: Any, usage: HarnessUsage | None
    ) -> HarnessResult:
        choice = first_completion_choice(response, synchronous=True)
        output = response_field(response_field(choice, "message"), "content") or ""
        return HarnessResult(self.name, "completed", output, usage=usage)

    def _complete(self, task: HarnessTask) -> HarnessResult:
        tracker = get_active_tracker()
        journal = get_active_journal()
        if journal is None and tracker is not None:
            tracker.check_budget()

        messages = []
        if task.system_prompt:
            messages.append({"role": "system", "content": task.system_prompt})
        messages.append({"role": "user", "content": task.prompt})
        timeout = task.timeout_seconds
        if timeout is None:
            timeout = self.config.timeout_seconds
        params = build_completion_kwargs(
            self.config.model
            or os.getenv("COMPLETION_MODEL")
            or DEFAULT_COMPLETION_MODEL,
            provider=self.config.provider,
            extra_kwargs={"messages": messages, "timeout": timeout},
        )
        scope = self.name
        fingerprint = journal.fingerprint(params) if journal is not None else ""
        if journal is not None:
            replay = journal.next_replay_entry(scope, fingerprint)
            if replay is not None:
                response, usage = replay
                return self._completion_result(
                    response, HarnessUsage(**usage) if usage else None
                )
            if tracker is not None:
                tracker.check_budget()

        from litellm import completion

        response = completion(**params)
        model = response_field(response, "model") or params["model"]

        def commit(record, snapshot):
            journal.record_completion(
                scope,
                fingerprint,
                response,
                model=model,
                source=self.name,
                usage=asdict(
                    HarnessUsage(
                        record.prompt_tokens,
                        record.completion_tokens,
                        record.total_tokens,
                        record.cached_prompt_tokens,
                        record.cost_usd,
                        model,
                    )
                ),
                usage_snapshot=snapshot,
            )

        if tracker is not None:
            record = tracker.record_response(
                response,
                model=model,
                source=self.name,
                messages=messages,
                api_base=params.get("api_base"),
                commit=commit if journal is not None else None,
            )
            usage = HarnessUsage(
                record.prompt_tokens,
                record.completion_tokens,
                record.total_tokens,
                record.cached_prompt_tokens,
                record.cost_usd,
                model,
            )
        else:
            prompt, completion_tokens, total, cached, _ = extract_usage(
                response, messages=messages
            )
            cost, _ = estimate_cost_usd(
                model,
                prompt,
                completion_tokens,
                cached_prompt_tokens=cached,
                response=response,
                api_base=params.get("api_base"),
            )
            usage = HarnessUsage(prompt, completion_tokens, total, cached, cost, model)
            if journal is not None:
                journal.record_completion(
                    scope,
                    fingerprint,
                    response,
                    model=model,
                    source=self.name,
                    usage=asdict(usage),
                )
        return self._completion_result(response, usage)

    def _run_with_prompt(self, task: HarnessTask) -> HarnessResult:
        task = replace(task, system_prompt=self.compose_system_prompt(task))
        if self._runner is None:
            return self._complete(task)

        response = self._runner(task, self.config)
        if isinstance(response, HarnessResult):
            return response
        if isinstance(response, str):
            return HarnessResult(self.name, "completed", response)
        usage = None
        if response_field(response, "usage") is not None:
            prompt, completion, total, cached, _ = extract_usage(response)
            usage = HarnessUsage(
                prompt,
                completion,
                total,
                cached,
                model=response_field(response, "model"),
            )
        return self._completion_result(response, usage)

    def run_task(
        self, task: HarnessTask, *, on_event: HarnessEventCallback | None = None
    ) -> HarnessResult:
        """Run a task and emit lifecycle events in execution order.

        A supplied runner receives the composed system prompt and can return text,
        a chat completion response, or a HarnessResult.
        """
        started = perf_counter()
        events: list[HarnessEvent] = []

        def emit(kind: str, content: str = "", **data: Any) -> None:
            event = HarnessEvent(kind, self.name, content=content, data=data)
            events.append(event)
            if on_event is not None:
                on_event(event)

        emit("start", stage=task.stage)
        try:
            result = self._run_with_prompt(task)
        except BudgetExceededError as error:
            try:
                emit("error", str(error), exit_code=1)
            finally:
                raise error
        except CheckpointError:
            raise
        except Exception as error:
            result = HarnessResult(
                self.name, "failed", "", exit_code=1, metadata={"error": str(error)}
            )

        for event in result.events:
            events.append(event)
            if on_event is not None:
                on_event(event)
        if result.ok or result.output_text:
            emit("text", result.output_text)
        if result.usage is not None:
            emit("usage", **result.usage.to_dict())
        if result.ok:
            emit("complete", exit_code=result.exit_code)
        else:
            emit(
                "error",
                result.metadata.get("error", "Harness task failed."),
                exit_code=result.exit_code,
            )
        return replace(
            result,
            harness=self.name,
            duration_seconds=perf_counter() - started,
            events=events,
        )

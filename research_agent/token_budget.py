"""Account for chat completion usage and enforce cumulative run budgets."""

import argparse
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime
from decimal import Decimal
from ipaddress import ip_address
from pathlib import Path
from threading import RLock
from typing import Any, Literal
from urllib.parse import urlsplit

import global_state
from research_agent.response_utils import response_field

logger = logging.getLogger(__name__)
LimitType = Literal["tokens", "cost_usd"]


class BudgetExceededError(RuntimeError):
    def __init__(
        self, limit_type: LimitType, limit_value: int | float, current_value: int | float,
        snapshot: dict[str, Any],
    ) -> None:
        self.limit_type = limit_type
        self.limit_value = limit_value
        self.current_value = current_value
        self.snapshot = snapshot
        super().__init__(
            f"{_budget_name(limit_type)} budget reached: "
            f"{_format_amount(limit_type, current_value)} used of {_format_amount(limit_type, limit_value)}."
        )


@dataclass(frozen=True)
class UsageRecord:
    timestamp: str
    model: str
    source: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_prompt_tokens: int = 0
    cost_usd: float | None = None
    estimated: bool = False
    cost_estimated: bool = False


def _parse_limit(value: str, name: str, parse: type[int] | type[float]) -> int | float | None:
    if not value.strip():
        return None
    try:
        amount = parse(value)
    except ValueError:
        raise ValueError(f"{name} must be a non-negative {'integer' if parse is int else 'finite number'}.") from None
    if amount < 0 or (isinstance(amount, float) and not math.isfinite(amount)):
        raise ValueError(f"{name} must be a non-negative {'integer' if parse is int else 'finite number'}.")
    return amount or None


def _parse_log_setting(value: str) -> bool:
    value = value.strip().lower()
    if value in {"", "true", "yes", "1", "on", "t", "y"}:
        return True
    if value in {"false", "no", "0", "off", "f", "n"}:
        return False
    raise ValueError("TOKEN_USAGE_LOG must be a boolean.")


@dataclass(frozen=True)
class BudgetConfig:
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    warn_ratio: float = 0.8
    log_each_call: bool = True
    report_path: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "BudgetConfig":
        env = os.environ if env is None else env
        try:
            warn_ratio = float(env.get("BUDGET_WARN_RATIO", "0.8"))
        except ValueError:
            raise ValueError("BUDGET_WARN_RATIO must be in (0, 1].") from None
        if not 0 < warn_ratio <= 1:
            raise ValueError("BUDGET_WARN_RATIO must be in (0, 1].")
        max_tokens = _parse_limit(env.get("MAX_TOKENS_BUDGET", ""), "MAX_TOKENS_BUDGET", int)
        max_cost = _parse_limit(env.get("MAX_COST_USD", ""), "MAX_COST_USD", float)
        return cls(
            max_tokens=int(max_tokens) if max_tokens is not None else None,
            max_cost_usd=float(max_cost) if max_cost is not None else None,
            warn_ratio=warn_ratio,
            log_each_call=_parse_log_setting(env.get("TOKEN_USAGE_LOG", "")),
            report_path=env.get("TOKEN_USAGE_REPORT_PATH", "").strip() or None,
        )


def _token_count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _message_text(message: Any) -> str:
    content = response_field(message, "content")
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, (list, tuple)):
        parts = [text for part in content if isinstance(text := response_field(part, "text"), str)]
    else:
        parts = []
    for field in ("tool_calls", "function_call", "tool_use", "reasoning_content"):
        if value := response_field(message, field):
            parts.append(str(value))
    return "\n".join(parts)


def _estimate_tokens(text: str, model: str) -> int:
    if not text:
        return 1
    try:
        import tiktoken

        try:
            encoding = tiktoken.encoding_for_model(model.rsplit("/", 1)[-1])
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")
        return max(1, len(encoding.encode_ordinary(text)))
    except Exception:
        # Optional package or encoding data may be unavailable.
        return max(1, math.ceil(len(text) / 4))


def extract_usage(
    response: Any, *, messages: list[Any] | None = None,
) -> tuple[int, int, int, int, bool]:
    """Return prompt, completion, total, cached prompt tokens, and an estimate flag."""
    usage = response_field(response, "usage")
    prompt = _token_count(response_field(usage, "prompt_tokens"))
    completion = _token_count(response_field(usage, "completion_tokens"))
    total = _token_count(response_field(usage, "total_tokens"))
    cache_details = response_field(usage, "prompt_tokens_details")
    cached = _token_count(response_field(cache_details, "cached_tokens"))
    native_cache = _token_count(response_field(usage, "cache_read_input_tokens")) or 0
    if cached is None:
        cached = native_cache
    if prompt is None:
        native_prompt = _token_count(response_field(usage, "input_tokens"))
        if native_prompt is not None:
            # Anthropic reports these three categories separately.
            cache_write = _token_count(response_field(usage, "cache_creation_input_tokens")) or 0
            prompt = native_prompt + native_cache + cache_write
    if completion is None:
        completion = _token_count(response_field(usage, "output_tokens"))
    if prompt is not None or completion is not None or total is not None:
        if prompt is None:
            prompt = max(0, (total or 0) - (completion or 0))
        if completion is None:
            completion = max(0, (total or 0) - prompt)
        return prompt, completion, total if total is not None else prompt + completion, cached, False

    model = response_field(response, "model") or ""
    prompt_text = "\n".join(filter(None, map(_message_text, messages or [])))
    completion_text = "\n".join(filter(None, (
        _message_text(response_field(choice, "message", choice))
        for choice in (response_field(response, "choices") or [response])
    )))
    prompt = _estimate_tokens(prompt_text, model)
    completion = _estimate_tokens(completion_text, model)
    return prompt, completion, prompt + completion, 0, True


# Reference USD rates per million text tokens: input, output, cached input.
# Provider-reported cost takes precedence over these estimates.
MODEL_PRICING_PER_MILLION: dict[str, tuple[float, float, float]] = {
    "gpt-4o": (2.50, 10.00, 1.25),
    "gpt-4o-2024-05-13": (5.00, 15.00, 5.00),
    "gpt-4o-mini": (0.15, 0.60, 0.075),
    "gpt-4.1": (2.00, 8.00, 0.50),
    "gpt-4.1-mini": (0.40, 1.60, 0.10),
    "gpt-4.1-nano": (0.10, 0.40, 0.025),
    "o1": (15.00, 60.00, 7.50),
    "o1-mini": (1.10, 4.40, 0.55),
    "o3": (2.00, 8.00, 0.50),
    "o3-mini": (1.10, 4.40, 0.55),
    "o4-mini": (1.10, 4.40, 0.275),
    "claude-sonnet-4-5": (3.00, 15.00, 0.30),
    "claude-sonnet-4": (3.00, 15.00, 0.30),
    "claude-haiku-4-5": (1.00, 5.00, 0.10),
    "gemini-2.5-flash": (0.30, 2.50, 0.03),
    "gemini-2.5-flash-lite": (0.10, 0.40, 0.01),
    "gemini-2.5-pro": (1.25, 10.00, 0.125),
    # Reference rates for the legacy DeepSeek V3.2 aliases.
    "deepseek-chat": (0.28, 0.42, 0.028),
    "deepseek-reasoner": (0.28, 0.42, 0.028),
}
_MODEL_DATE = re.compile(r"-(?:\d{4}-\d{2}-\d{2}|\d{8})$")


def _numeric_cost(value: Any) -> float | None:
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        try:
            number = float(value)
        except (ValueError, OverflowError):
            return None
        if math.isfinite(number) and number >= 0:
            return number
    return None


def _is_local(model: str, api_base: str | None) -> bool:
    if model.startswith(("ollama/", "vllm/")):
        return True
    if api_base:
        try:
            host = urlsplit(api_base).hostname
            return host == "localhost" or (host is not None and ip_address(host).is_loopback)
        except ValueError:
            pass
    return False


def estimate_cost_usd(
    model: str, prompt_tokens: int, completion_tokens: int, *, cached_prompt_tokens: int = 0,
    response: Any = None, env: Mapping[str, str] | None = None, api_base: str | None = None,
) -> tuple[float | None, bool]:
    """Return the best available USD cost and whether it was estimated."""
    usage = response_field(response, "usage")
    # TrustedRouter reports the charge in microdollars. LiteLLM has no prices for it and can return 0.
    microdollars = _numeric_cost(response_field(usage, "cost_microdollars"))
    for value in (
        microdollars / 1_000_000 if microdollars is not None else None,
        response_field(response_field(response, "_hidden_params"), "response_cost"),
        response_field(usage, "cost"),
    ):
        if (cost := _numeric_cost(value)) is not None:
            return cost, False

    env = os.environ if env is None else env
    input_override = env.get("MODEL_COST_PER_1M_INPUT", "").strip()
    output_override = env.get("MODEL_COST_PER_1M_OUTPUT", "").strip()
    normalized = model.strip().lower()
    base_model = normalized.rsplit("/", 1)[-1]
    rates = MODEL_PRICING_PER_MILLION.get(base_model) or MODEL_PRICING_PER_MILLION.get(
        _MODEL_DATE.sub("", base_model.removesuffix("-latest"))
    )
    local = _is_local(normalized, api_base)
    if input_override or output_override:
        input_rate, output_rate, cached_rate = rates if rates and not local else (
            (0.0, 0.0, 0.0) if local else (None, None, None)
        )
        if input_override:
            input_rate = _parse_limit(input_override, "MODEL_COST_PER_1M_INPUT", float) or 0.0
            cached_rate = input_rate
        if output_override:
            output_rate = _parse_limit(output_override, "MODEL_COST_PER_1M_OUTPUT", float) or 0.0
        if (input_rate is None and prompt_tokens) or (output_rate is None and completion_tokens):
            return None, True
        rates = (input_rate or 0.0, output_rate or 0.0, cached_rate or 0.0)
    elif local:
        return 0.0, True

    if rates is not None:
        input_rate, output_rate, cached_rate = rates
        cached = min(cached_prompt_tokens, prompt_tokens)
        cost = (
            (prompt_tokens - cached) * input_rate + cached * cached_rate + completion_tokens * output_rate
        ) / 1_000_000
        return _numeric_cost(cost), True

    if usage is not None:
        try:
            from litellm import completion_cost

            return _numeric_cost(completion_cost(completion_response=response, model=model)), True
        except Exception:
            # An optional cost catalog can lack both the model and the response format.
            pass
    return None, True


@dataclass
class _Totals:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0
    total_cost_usd: Decimal = Decimal(0)
    unpriced_calls: int = 0

    @classmethod
    def from_summary(cls, summary: Mapping[str, Any]) -> "_Totals":
        values = {field.name: summary[field.name] for field in fields(cls) if field.name in summary}
        if "total_cost_usd" in values:
            values["total_cost_usd"] = Decimal(str(values["total_cost_usd"]))
        return cls(**values)

    def add(self, record: UsageRecord) -> None:
        self.calls += 1
        self.prompt_tokens += record.prompt_tokens
        self.completion_tokens += record.completion_tokens
        self.total_tokens += record.total_tokens
        self.cached_prompt_tokens += record.cached_prompt_tokens
        if record.cost_usd is None:
            self.unpriced_calls += 1
        else:
            self.total_cost_usd += Decimal(str(record.cost_usd))

    def summary(self) -> dict[str, int | float]:
        return {**vars(self), "total_cost_usd": float(self.total_cost_usd)}


def _budget_name(limit_type: LimitType) -> str:
    return "Token" if limit_type == "tokens" else "Cost"


def _format_amount(limit_type: LimitType, value: int | float) -> str:
    if limit_type == "tokens":
        return f"{value:,}"
    if 0 < value < 0.0001:
        return f"${value:.6g}"
    return f"${value:,.4f}"


def _format_cost(summary: Mapping[str, Any]) -> str:
    cost = _format_amount("cost_usd", summary["total_cost_usd"])
    if unpriced := summary["unpriced_calls"]:
        cost += f" ({unpriced:,} unpriced)"
    return cost


def _format_caps(summary: Mapping[str, Any], *, show_amount: bool) -> str:
    parts = []
    for limit_type, key in (("tokens", "max_tokens"), ("cost_usd", "max_cost_usd")):
        if (limit := summary[key]) is not None:
            amount = f"{_format_amount(limit_type, limit)} " if show_amount else ""
            ratio = summary[f"{limit_type}_utilization"]
            suffix = ""
            if limit_type == "cost_usd" and summary.get("unpriced_calls"):
                suffix = "; unpriced calls excluded"
            parts.append(f"{_budget_name(limit_type)} budget: {amount}({ratio:.0%} used{suffix})")
    return "".join(f" | {part}" for part in parts)


def format_usage_status(summary: Mapping[str, Any] | None = None) -> str:
    """Format a live or saved snapshot for the CLI and WebUI."""
    summary = summary if summary is not None else TokenBudgetTracker().snapshot()
    return (
        f"Prompt tokens: {summary['prompt_tokens']:,} | Completion tokens: {summary['completion_tokens']:,} "
        f"| Total: {summary['total_tokens']:,} | Cost: {_format_cost(summary)}"
        + _format_caps(summary, show_amount=True)
    )


class TokenBudgetTracker:
    def __init__(
        self, config: BudgetConfig | None = None, *,
        on_record: Callable[[UsageRecord], None] | None = None,
        on_warning: Callable[[str], None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config if config is not None else BudgetConfig()
        self._env = env
        self._lock = RLock()
        self._on_record = on_record
        self._on_warning = on_warning
        self.report_path = Path(self.config.report_path).expanduser().absolute() if self.config.report_path else None
        self.reset()

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TokenBudgetTracker":
        return cls(BudgetConfig.from_env(env), env=env)

    @property
    def calls(self) -> int:
        with self._lock:
            return self._totals.calls

    @property
    def prompt_tokens(self) -> int:
        with self._lock:
            return self._totals.prompt_tokens

    @property
    def completion_tokens(self) -> int:
        with self._lock:
            return self._totals.completion_tokens

    @property
    def total_tokens(self) -> int:
        with self._lock:
            return self._totals.total_tokens

    @property
    def cached_prompt_tokens(self) -> int:
        with self._lock:
            return self._totals.cached_prompt_tokens

    @property
    def total_cost_usd(self) -> float:
        with self._lock:
            return float(self._totals.total_cost_usd)

    @property
    def unpriced_calls(self) -> int:
        with self._lock:
            return self._totals.unpriced_calls

    @property
    def by_model(self) -> dict[str, dict[str, int | float]]:
        with self._lock:
            return {key: totals.summary() for key, totals in self._by_model.items()}

    @property
    def by_source(self) -> dict[str, dict[str, int | float]]:
        with self._lock:
            return {key: totals.summary() for key, totals in self._by_source.items()}

    @property
    def records(self) -> list[UsageRecord]:
        with self._lock:
            return list(self._records)

    def _limits(self) -> Iterator[tuple[LimitType, int | float, int | float]]:
        if self.config.max_tokens is not None:
            yield "tokens", self.config.max_tokens, self._totals.total_tokens
        if self.config.max_cost_usd is not None:
            yield "cost_usd", self.config.max_cost_usd, float(self._totals.total_cost_usd)

    def _budget_error(self) -> BudgetExceededError | None:
        for limit_type, limit, current in self._limits():
            if current >= limit:
                return BudgetExceededError(limit_type, limit, current, self.snapshot())
        return None

    def check_budget(self) -> None:
        with self._lock:
            if error := self._budget_error():
                raise error

    def seed_from_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        """Restore cumulative usage while keeping this attempt's limits and reporting settings."""
        with self._lock:
            self._totals = _Totals.from_summary(snapshot)
            self._by_model = {
                model: _Totals.from_summary(totals)
                for model, totals in snapshot.get("by_model", {}).items()
            }
            self._by_source = {
                source: _Totals.from_summary(totals)
                for source, totals in snapshot.get("by_source", {}).items()
            }
            self._records.clear()
            self._warned.clear()

    def record_response(
        self, response: Any, *, model: str, source: str = "llm", messages: list[Any] | None = None,
        cost_usd: float | None = None, api_base: str | None = None,
        log_call: Callable[[str], None] | None = None, log_warning: Callable[[str], None] | None = None,
        commit: Callable[[UsageRecord, dict[str, Any]], None] | None = None,
    ) -> UsageRecord:
        prompt, completion, total, cached, estimated = extract_usage(response, messages=messages)
        cost = _numeric_cost(cost_usd)
        cost_estimated = False
        if cost is None:
            cost, cost_estimated = estimate_cost_usd(
                model, prompt, completion, cached_prompt_tokens=cached,
                response=response, env=self._env, api_base=api_base,
            )
        record = UsageRecord(
            datetime.now(UTC).isoformat(), model, source, prompt, completion, total, cached,
            cost, estimated, cost_estimated,
        )
        return self._record(record, log_call=log_call, log_warning=log_warning, commit=commit)

    def record_usage(
        self, *, model: str, source: str, prompt_tokens: int, completion_tokens: int,
        total_tokens: int, cached_prompt_tokens: int = 0, cost_usd: float | None = None,
    ) -> UsageRecord:
        """Record normalized usage without requiring a provider response."""
        cost = _numeric_cost(cost_usd)
        cost_estimated = False
        if cost is None:
            cost, cost_estimated = estimate_cost_usd(
                model, prompt_tokens, completion_tokens,
                cached_prompt_tokens=cached_prompt_tokens, env=self._env,
            )
        return self._record(UsageRecord(
            datetime.now(UTC).isoformat(), model, source, prompt_tokens, completion_tokens,
            total_tokens, cached_prompt_tokens, cost, False, cost_estimated,
        ))

    def _record(
        self,
        record: UsageRecord,
        *,
        log_call: Callable[[str], None] | None = None,
        log_warning: Callable[[str], None] | None = None,
        commit: Callable[[UsageRecord, dict[str, Any]], None] | None = None,
    ) -> UsageRecord:
        warnings = []
        with self._lock:
            if commit is None:
                self._totals.add(record)
                self._by_model.setdefault(record.model, _Totals()).add(record)
                self._by_source.setdefault(record.source, _Totals()).add(record)
            else:
                self._commit_record(record, commit)
            self._records.append(record)
            for limit_type, limit, current in self._limits():
                if limit_type not in self._warned and current / limit >= self.config.warn_ratio:
                    self._warned.add(limit_type)
                    warnings.append(
                        f"{_budget_name(limit_type)} budget at {current / limit:.0%} "
                        f"({_format_amount(limit_type, current)} of {_format_amount(limit_type, limit)})."
                    )
            if (
                self.config.max_cost_usd is not None
                and record.cost_usd is None
                and "unpriced_cost" not in self._warned
            ):
                self._warned.add("unpriced_cost")
                warnings.append(
                    f"Cost budget cannot account for unpriced model '{record.model}'; "
                    "set MODEL_COST_PER_1M_INPUT and MODEL_COST_PER_1M_OUTPUT or MAX_TOKENS_BUDGET."
                )
            error = self._budget_error()
            if self.report_path and self.report_path.suffix.lower() == ".jsonl":
                try:
                    self.report_path.parent.mkdir(parents=True, exist_ok=True)
                    with self.report_path.open("a", encoding="utf-8") as file:
                        file.write(json.dumps(asdict(record)) + "\n")
                except OSError:
                    logger.exception("Could not append token usage to the JSONL report.")

        try:
            if self.config.log_each_call:
                (log_call or logger.info)(self.format_call_line(record))
            if self._on_record is not None:
                self._on_record(record)
            for warning in warnings:
                (log_warning or logger.warning)(warning)
                if self._on_warning is not None:
                    self._on_warning(warning)
        finally:
            if error is not None:
                raise error
        return record

    def _commit_record(
        self, record: UsageRecord, commit: Callable[[UsageRecord, dict[str, Any]], None],
    ) -> None:
        # Hold the tracker lock through the commit so the snapshot and response agree.
        totals, by_model, by_source = self._totals, self._by_model, self._by_source
        self._totals = replace(totals)
        self._by_model = {**by_model, record.model: replace(by_model.get(record.model, _Totals()))}
        self._by_source = {**by_source, record.source: replace(by_source.get(record.source, _Totals()))}
        self._totals.add(record)
        self._by_model[record.model].add(record)
        self._by_source[record.source].add(record)
        try:
            commit(record, self.snapshot())
        except BaseException:
            self._totals, self._by_model, self._by_source = totals, by_model, by_source
            raise

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            summary: dict[str, Any] = {
                **self._totals.summary(),
                "by_model": self.by_model,
                "by_source": self.by_source,
                "max_tokens": self.config.max_tokens,
                "max_cost_usd": self.config.max_cost_usd,
                "budget_warn_ratio": self.config.warn_ratio,
                "remaining_tokens": None,
                "remaining_cost_usd": None,
                "tokens_utilization": None,
                "cost_usd_utilization": None,
            }
            for limit_type, limit, current in self._limits():
                remaining = (
                    limit - current if limit_type == "tokens"
                    else float(Decimal(str(limit)) - self._totals.total_cost_usd)
                )
                summary[f"remaining_{limit_type}"] = max(0, remaining)
                summary[f"{limit_type}_utilization"] = current / limit
            return summary

    def format_call_line(self, record: UsageRecord) -> str:
        summary = self.snapshot()
        estimate = "~" if record.estimated else ""
        return (
            f"{record.source} ({record.model}) | +{estimate}{record.prompt_tokens:,} in / "
            f"+{estimate}{record.completion_tokens:,} out / +{estimate}{record.total_tokens:,} total "
            f"| Total: {summary['total_tokens']:,} | Cost: {_format_cost(summary)}"
            + _format_caps(summary, show_amount=False)
        )

    def format_status_bar(self) -> str:
        return format_usage_status(self.snapshot())

    def write_report(self, path: str | Path) -> Path:
        path = Path(path).expanduser()
        with self._lock:
            report = {**self.snapshot(), "records": [asdict(record) for record in self._records]}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return path

    def reset(self) -> None:
        with self._lock:
            self._totals = _Totals()
            self._by_model: dict[str, _Totals] = {}
            self._by_source: dict[str, _Totals] = {}
            self._records: list[UsageRecord] = []
            self._warned: set[str] = set()


_ACTIVE_TRACKER: ContextVar[TokenBudgetTracker | None] = ContextVar("active_usage_tracker", default=None)


def get_active_tracker() -> TokenBudgetTracker | None:
    return _ACTIVE_TRACKER.get() or global_state.ACTIVE_USAGE_TRACKER


def set_active_tracker(tracker: TokenBudgetTracker | None) -> Token[TokenBudgetTracker | None]:
    return _ACTIVE_TRACKER.set(tracker)


@contextmanager
def use_tracker(tracker: TokenBudgetTracker, *, publish_global: bool = False) -> Iterator[TokenBudgetTracker]:
    previous = global_state.ACTIVE_USAGE_TRACKER
    token = set_active_tracker(tracker)
    if publish_global:
        global_state.ACTIVE_USAGE_TRACKER = tracker
    try:
        yield tracker
    finally:
        if publish_global:
            global_state.ACTIVE_USAGE_TRACKER = previous
        _ACTIVE_TRACKER.reset(token)


def add_budget_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max_tokens_budget", type=int, default=None, help="Run token limit (0 disables it).")
    parser.add_argument("--max_cost_usd", type=float, default=None, help="Run cost limit in USD (0 disables it).")
    parser.add_argument("--usage_report", type=str, default=None, help="Write a JSON or JSONL usage report.")


def budget_env_with_overrides(args: argparse.Namespace) -> dict[str, str]:
    env = dict(os.environ)
    for arg, name in (
        ("max_tokens_budget", "MAX_TOKENS_BUDGET"),
        ("max_cost_usd", "MAX_COST_USD"),
        ("usage_report", "TOKEN_USAGE_REPORT_PATH"),
    ):
        if (value := getattr(args, arg, None)) is not None:
            env[name] = str(value)
    return env


@contextmanager
def track_usage_run(tracker: TokenBudgetTracker) -> Iterator[TokenBudgetTracker]:
    """Bind a run's tracker and finalize its CLI summary and report."""
    with use_tracker(tracker, publish_global=True):
        try:
            yield tracker
        finally:
            if global_state.PRINT_USAGE_SUMMARY.get():
                print(tracker.format_status_bar())
            if tracker.report_path and tracker.report_path.suffix.lower() != ".jsonl":
                try:
                    tracker.write_report(tracker.report_path)
                except OSError:
                    logger.exception("Could not write the token usage report.")


def summarize_budget_config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    config = BudgetConfig.from_env(env)
    return {
        "max_tokens_budget": config.max_tokens,
        "max_cost_usd": config.max_cost_usd,
        "budget_warn_ratio": config.warn_ratio,
        "token_usage_log": config.log_each_call,
        "report_path": config.report_path,
    }

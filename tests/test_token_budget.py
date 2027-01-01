import asyncio
import json
import runpy
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import test_agent_resilience
import test_webui_and_dispatch
from test_agent_resilience import ROOT, stub

import global_state
import main_ai_researcher as launcher
from research_agent.token_budget import (
    BudgetConfig,
    BudgetExceededError,
    TokenBudgetTracker,
    estimate_cost_usd,
    extract_usage,
    get_active_tracker,
    summarize_budget_config,
    use_tracker,
)

agent_runtime = test_agent_resilience.agent_runtime
offline_inno = test_agent_resilience.offline_inno
runners = test_webui_and_dispatch.runners
web = test_webui_and_dispatch.web

RESPONSE = {
    "choices": [{"message": {"content": "Answer"}}],
    "usage": {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10},
}
MESSAGES = [{"role": "user", "content": "Prompt"}]


@pytest.fixture(autouse=True)
def offline_budget(monkeypatch):
    for name in ("tiktoken", "litellm"):
        monkeypatch.setitem(sys.modules, name, None)
    for name in (
        "MAX_TOKENS_BUDGET", "MAX_COST_USD", "BUDGET_WARN_RATIO", "TOKEN_USAGE_LOG",
        "TOKEN_USAGE_REPORT_PATH", "MODEL_COST_PER_1M_INPUT", "MODEL_COST_PER_1M_OUTPUT",
        "LLM_PROVIDER", "API_BASE_URL", "OPENAI_API_BASE", "OPENAI_BASE_URL", "OPENAI_API_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(global_state, "ACTIVE_USAGE_TRACKER", None)
    monkeypatch.setattr(global_state, "LAST_USAGE_SUMMARY", None)


def test_budget_config_defaults_and_overrides():
    assert BudgetConfig.from_env({}) == BudgetConfig()
    assert BudgetConfig.from_env({
        "MAX_TOKENS_BUDGET": " 5000 ", "MAX_COST_USD": "1.25",
        "BUDGET_WARN_RATIO": "1", "TOKEN_USAGE_LOG": " OFF ",
        "TOKEN_USAGE_REPORT_PATH": "reports/run.json",
    }) == BudgetConfig(5000, 1.25, 1, False, "reports/run.json")
    assert BudgetConfig.from_env({
        "MAX_TOKENS_BUDGET": "0", "MAX_COST_USD": "0", "TOKEN_USAGE_REPORT_PATH": " ",
    }) == BudgetConfig()
    assert BudgetConfig.from_env({"MAX_TOKENS_BUDGET": "", "MAX_COST_USD": " "}) == BudgetConfig()


@pytest.mark.parametrize(("key", "value"), [
    ("MAX_TOKENS_BUDGET", "-1"), ("MAX_TOKENS_BUDGET", "1.5"), ("MAX_TOKENS_BUDGET", "NaN"),
    ("MAX_TOKENS_BUDGET", "inf"), ("MAX_TOKENS_BUDGET", "bad"),
    ("MAX_COST_USD", "-1"), ("MAX_COST_USD", "NaN"), ("MAX_COST_USD", "inf"),
    ("MAX_COST_USD", "-inf"), ("MAX_COST_USD", "bad"),
    ("BUDGET_WARN_RATIO", "0"), ("BUDGET_WARN_RATIO", "-0.1"), ("BUDGET_WARN_RATIO", "1.01"),
    ("BUDGET_WARN_RATIO", "NaN"), ("BUDGET_WARN_RATIO", "inf"), ("BUDGET_WARN_RATIO", "bad"),
    ("TOKEN_USAGE_LOG", "sometimes"),
])
def test_invalid_budget_config(key, value):
    with pytest.raises(ValueError, match=key):
        BudgetConfig.from_env({key: value})


@pytest.mark.parametrize("response", [
    {"usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16,
               "prompt_tokens_details": {"cached_tokens": 3}}},
    SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=4,
                                          prompt_tokens_details=SimpleNamespace(cached_tokens=3))),
    {"usage": {"input_tokens": 7, "output_tokens": 4, "cache_read_input_tokens": 3,
               "cache_creation_input_tokens": 2}},
])
def test_extract_reported_usage(response):
    assert extract_usage(response) == (12, 4, 16, 3, False)


def test_extract_missing_usage_uses_local_estimate():
    response = {
        "usage": {},
        "choices": [{"message": {"content": "12345"}}],
    }
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "123456789"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,ignored"}},
    ]}]
    assert extract_usage(response, messages=messages) == (3, 2, 5, 0, True)


def test_optional_tokenizer(monkeypatch):
    encode = Mock(return_value=[1])
    lookup = Mock(return_value=SimpleNamespace(encode_ordinary=encode))
    stub(monkeypatch, "tiktoken", encoding_for_model=lookup)
    response = {"model": "openai/gpt-4o", "choices": RESPONSE["choices"]}
    assert extract_usage(response, messages=MESSAGES) == (1, 1, 2, 0, True)
    assert lookup.call_args.args == ("gpt-4o",)
    assert [call.args[0] for call in encode.call_args_list] == ["Prompt", "Answer"]


@pytest.mark.parametrize(("model", "expected"), [
    ("gpt-4o", 12.50),
    ("openai/gpt-4o", 12.50),
    ("openrouter/openai/gpt-4o", 12.50),
    ("gpt-4o-mini-2024-07-18", 0.75),
    ("gpt-4.1", 10.00),
    ("o1", 75.00),
    ("o3-mini", 5.50),
    ("anthropic/claude-sonnet-4-5-20250929", 18.00),
    ("gemini/gemini-2.5-flash", 2.80),
    ("deepseek/deepseek-chat", 0.70),
    ("deepseek/deepseek-reasoner", 0.70),
    ("ollama/qwen3:8b", 0),
    ("vllm/openai/gpt-4o", 0),
])
def test_builtin_pricing(model, expected):
    cost, estimated = estimate_cost_usd(model, 1_000_000, 1_000_000, env={})
    assert cost == pytest.approx(expected)
    assert estimated


def test_trustedrouter_reported_charge_wins_over_litellm():
    response = SimpleNamespace(_hidden_params={"response_cost": 0.0}, usage=SimpleNamespace(cost_microdollars=1250))
    assert estimate_cost_usd("openai/provider/model", 100, 100, response=response, env={}) == (0.00125, False)


def test_cost_precedence_and_cache_rates():
    response = SimpleNamespace(_hidden_params={"response_cost": 0}, usage=SimpleNamespace(cost=2))
    override = {"MODEL_COST_PER_1M_INPUT": "4", "MODEL_COST_PER_1M_OUTPUT": "6"}
    assert estimate_cost_usd("gpt-4o", 500_000, 500_000, response=response, env=override) == (0, False)
    assert estimate_cost_usd("unknown", 0, 0, response={"usage": {"cost": 2}}, env={}) == (2, False)
    assert estimate_cost_usd("vllm/custom", 500_000, 500_000, env=override) == (5, True)
    assert estimate_cost_usd("unknown", 500_000, 500_000, env=override) == (5, True)
    assert estimate_cost_usd("gpt-4o", 1_000_000, 0, cached_prompt_tokens=500_000, env={}) == (1.875, True)
    assert estimate_cost_usd("openai/gpt-4o", 1_000_000, 0, api_base="http://[::1]:8000/v1", env={}) == (0, True)


def test_unknown_model_and_optional_litellm_prices(monkeypatch):
    assert estimate_cost_usd("unknown", 1, 1, response=RESPONSE, env={}) == (None, True)
    lookup = Mock(return_value=0.5)
    stub(monkeypatch, "litellm", completion_cost=lookup)
    assert estimate_cost_usd("unknown", 1, 1, response=RESPONSE, env={}) == (0.5, True)
    lookup.assert_called_once_with(completion_response=RESPONSE, model="unknown")
    lookup.side_effect = ValueError("model missing")
    assert estimate_cost_usd("unknown", 1, 1, response=RESPONSE, env={}) == (None, True)


def test_parallel_accumulation_report_breakdowns_and_reset(tmp_path):
    stream = tmp_path / "nested" / "usage.jsonl"
    tracker = TokenBudgetTracker(BudgetConfig(report_path=str(stream), log_each_call=False))
    response = {**RESPONSE, "usage": {**RESPONSE["usage"], "prompt_tokens_details": {"cached_tokens": 2}}}

    def record(number):
        return tracker.record_response(
            response, model="gpt-4o" if number % 2 else "unknown",
            source="Survey" if number % 3 else "Code", messages=MESSAGES,
            cost_usd=0.00001 if number % 2 else None,
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(record, range(60)))
    first = records[1]
    assert datetime.fromisoformat(first.timestamp).utcoffset() == timedelta(0)
    status = tracker.format_status_bar()
    assert "Prompt tokens: 360 | Completion tokens: 240 | Total: 600 | Cost: $0.0003 (30 unpriced)" == status
    assert "Survey (gpt-4o) | +6 in / +4 out / +10 total | Total: 600" in tracker.format_call_line(first)
    summary = tracker.snapshot()
    assert summary["calls"] == 60
    assert summary["cached_prompt_tokens"] == 120
    assert summary["by_model"]["gpt-4o"]["cached_prompt_tokens"] == 60
    assert summary["by_source"]["Code"]["total_tokens"] == 200
    assert summary["remaining_tokens"] is None
    assert "Prompt" not in json.dumps(summary)

    path = tracker.write_report(tmp_path / "another-directory" / "usage.json")
    report = json.loads(path.read_text())
    assert report["by_source"] == summary["by_source"]
    assert len(report["records"]) == 60
    assert [json.loads(line) for line in stream.read_text().splitlines()] == report["records"]
    tracker.reset()
    assert tracker.calls == 0
    assert tracker.snapshot()["by_model"] == tracker.snapshot()["by_source"] == {}
    assert tracker.records == []
    assert len(stream.read_text().splitlines()) == 60


def test_warnings_fire_once_per_limit_and_reset():
    warned, records = Mock(), Mock()
    tracker = TokenBudgetTracker(
        BudgetConfig(max_tokens=25, max_cost_usd=0.10, warn_ratio=0.4, log_each_call=False),
        on_warning=warned, on_record=records,
    )
    tracker.record_response(RESPONSE, model="test", cost_usd=0.02)
    assert warned.call_count == 1
    assert "Token budget at 40%" in warned.call_args.args[0]
    tracker.record_response(RESPONSE, model="test", cost_usd=0.03)
    assert warned.call_count == 2
    assert records.call_count == 2
    assert "Cost budget at 50%" in warned.call_args.args[0]
    assert "Token budget: 25 (80% used)" in tracker.format_status_bar()
    tracker.record_response({"usage": {"total_tokens": 0}}, model="test", cost_usd=0)
    assert warned.call_count == 2
    assert tracker.snapshot()["remaining_tokens"] == 5
    assert tracker.snapshot()["remaining_cost_usd"] == 0.05
    tracker.reset()
    tracker.record_response(RESPONSE, model="test", cost_usd=0.05)
    assert warned.call_count == 4


@pytest.mark.parametrize(("caps", "limit_type", "limit", "current"), [
    ({"max_tokens": 15}, "tokens", 15, 20),
    ({"max_tokens": 20}, "tokens", 20, 20),
    ({"max_cost_usd": 0.15}, "cost_usd", 0.15, 0.2),
    ({"max_cost_usd": 0.2}, "cost_usd", 0.2, 0.2),
])
def test_hard_post_call_and_pre_call_budgets(tmp_path, caps, limit_type, limit, current):
    path = tmp_path / "records.jsonl"
    tracker = TokenBudgetTracker(BudgetConfig(report_path=str(path), **caps))
    tracker.check_budget()
    tracker.record_response(RESPONSE, model="test", cost_usd=0.1)
    tracker.check_budget()
    with pytest.raises(BudgetExceededError, match="budget reached") as first:
        tracker.record_response(RESPONSE, model="test", cost_usd=0.1)
    with pytest.raises(BudgetExceededError) as second:
        tracker.check_budget()
    assert first.value.limit_type == second.value.limit_type == limit_type
    assert first.value.limit_value == second.value.limit_value == limit
    assert first.value.current_value == second.value.current_value == current
    assert first.value.snapshot == second.value.snapshot == tracker.snapshot()
    assert len(path.read_text().splitlines()) == tracker.calls == 2


def test_context_precedence_and_cross_thread_visibility():
    published = TokenBudgetTracker()
    local = TokenBudgetTracker()
    with ThreadPoolExecutor(max_workers=1) as worker:
        with use_tracker(published, publish_global=True):
            with use_tracker(local):
                assert get_active_tracker() is local
                assert worker.submit(get_active_tracker).result() is published
            assert get_active_tracker() is published
        assert worker.submit(get_active_tracker).result() is None
    assert global_state.ACTIVE_USAGE_TRACKER is None


def test_budget_diagnostics_only_include_budget_fields():
    summary = summarize_budget_config({
        "OPENAI_API_KEY": "ignored", "MAX_TOKENS_BUDGET": "40", "TOKEN_USAGE_LOG": "no",
    })
    assert summary == {
        "max_tokens_budget": 40, "max_cost_usd": None, "budget_warn_ratio": 0.8,
        "token_usage_log": False, "report_path": None,
    }


def test_metachain_sync_and_async_track_and_log(agent_runtime):
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=25))
    agent = SimpleNamespace(name="Survey", model="openai/gpt-4o", instructions="System",
                            examples=[], functions=[], tool_choice=None)
    agent_runtime.completion.return_value = agent_runtime.acompletion.return_value = RESPONSE
    client = agent_runtime.MetaChain(usage_tracker=tracker)
    alternate = TokenBudgetTracker()
    with use_tracker(alternate):
        assert client.get_chat_completion(agent, MESSAGES, {}, None, False, False) == RESPONSE
        assert asyncio.run(client.get_chat_completion_async(agent, MESSAGES, {}, None, False, False)) == RESPONSE
    assert alternate.calls == 0
    assert tracker.calls == 2
    assert tracker.snapshot()["by_source"]["Survey"]["total_tokens"] == 20
    for record in tracker.records:
        assert record.model == agent_runtime.completion.call_args.kwargs["model"]
    usage = [call for call in client.logger.info.call_args_list if call.kwargs["title"] == "Token Usage"]
    warnings = [call for call in client.logger.info.call_args_list if call.kwargs["title"] == "Budget Warning"]
    assert len(usage) == 2
    assert usage[-1].kwargs["color"] == "cyan"
    assert "+6 in / +4 out / +10 total | Total: 20" in usage[-1].args[0]
    assert len(warnings) == 1 and warnings[0].kwargs["color"] == "yellow"


def test_metachain_propagates_hard_budget_without_retry(agent_runtime):
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=9, log_each_call=False))
    agent = SimpleNamespace(name="Survey", model="gpt-4o", instructions="System",
                            examples=[], functions=[], tool_choice=None)
    agent_runtime.acompletion.return_value = RESPONSE
    client = agent_runtime.MetaChain()
    with use_tracker(tracker):
        with pytest.raises(BudgetExceededError) as trip:
            asyncio.run(client.run_async(agent, MESSAGES))
        with pytest.raises(BudgetExceededError):
            client.get_chat_completion(agent, MESSAGES, {}, None, False, False)
        with pytest.raises(BudgetExceededError):
            asyncio.run(client.run_async(agent, MESSAGES))
    agent_runtime.completion.assert_not_called()
    agent_runtime.acompletion.assert_awaited_once()
    assert client.logger.info.call_args.kwargs == {"title": "Budget Exceeded", "color": "red"}
    assert all(call.kwargs["title"] != "Token Usage" for call in client.logger.info.call_args_list)
    outcome = SimpleNamespace(exception=lambda: trip.value)
    assert agent_runtime.should_retry_error(SimpleNamespace(outcome=outcome)) is False


def test_metachain_propagates_breaker_from_llm_tool(agent_runtime):
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=15))
    client = agent_runtime.MetaChain(usage_tracker=tracker)

    def auxiliary():
        tracker.record_response(RESPONSE, model="gpt-4o", source="file_surfer")

    agent_runtime.function_to_json.return_value = {
        "function": {"parameters": {"properties": {}, "required": []}},
    }
    agent = SimpleNamespace(name="Survey", model="gpt-4o", instructions="System",
                            examples=[], functions=[auxiliary], tool_choice=None, handle_mm_func=None,
                            parallel_tool_calls=False)
    agent_runtime.acompletion.return_value = {
        **RESPONSE,
        "choices": [{"message": {"tool_calls": [
            {"id": "one", "function": {"name": "auxiliary", "arguments": "{}"}},
        ]}}],
    }
    with pytest.raises(BudgetExceededError):
        asyncio.run(client.run_async(agent, MESSAGES))
    assert tracker.snapshot()["by_source"]["file_surfer"]["calls"] == 1
    assert client.logger.info.call_args.kwargs["title"] == "Budget Exceeded"


def test_paper_client_records_usage_and_propagates_breaker(monkeypatch):
    class OfflineAPIError(Exception):
        pass

    stub(monkeypatch, "openai", RateLimitError=OfflineAPIError, APITimeoutError=OfflineAPIError,
         APIConnectionError=OfflineAPIError)
    stub(monkeypatch, "backoff", on_exception=lambda *_, **__: lambda fn: fn, expo=Mock())
    stub(monkeypatch, "tiktoken", encoding_for_model=lambda _: SimpleNamespace(encode=lambda text: list(text)))
    module = runpy.run_path(str(ROOT / "benchmark_collection/utils/openai_utils.py"))
    client_class = module["GPTClient"]
    client = client_class.__new__(client_class)
    client.model = "gpt-4o-mini"
    create = AsyncMock(return_value=RESPONSE)
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=15))
    with use_tracker(tracker):
        assert asyncio.run(client.chat("Prompt", log_path="")) == "Answer"
        with pytest.raises(BudgetExceededError):
            asyncio.run(client.chat("Prompt", log_path=""))
        with pytest.raises(BudgetExceededError):
            asyncio.run(client.chat("Prompt", log_path=""))
    assert create.await_count == 2
    assert tracker.snapshot()["by_source"]["Paper Agent"]["total_tokens"] == 20


def test_dispatch_and_webui_show_final_usage(web, runners, monkeypatch, tmp_path):
    plan, _ = runners
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MAX_TOKENS_BUDGET", "30")
    monkeypatch.setenv("MAX_COST_USD", "1.5")
    monkeypatch.setenv("BUDGET_WARN_RATIO", "0.7")
    monkeypatch.setenv("TOKEN_USAGE_LOG", "no")
    monkeypatch.setenv("TOKEN_USAGE_REPORT_PATH", "reports/run.json")
    parsed = launcher.get_args_research(["--max_tokens_budget", "0", "--max_cost_usd", "2"])
    assert parsed.max_tokens_budget is None and parsed.max_cost_usd == 2

    def run(args, *_):
        assert args.max_tokens_budget == 30
        assert args.max_cost_usd == 1.5
        assert args.usage_report == "reports/run.json"
        tracker = get_active_tracker()
        assert tracker is global_state.ACTIVE_USAGE_TRACKER
        assert tracker.config.warn_ratio == 0.7
        assert tracker.config.log_each_call is False
        tracker.record_response(RESPONSE, model="offline", source="Survey", cost_usd=0.01)
        return "Result"

    plan.side_effect = run
    answer, status, _ = web["run_ai_researcher"]("idea", "references", launcher.DETAILED_IDEA_MODE)
    assert answer == "Result"
    assert "Prompt tokens: 6 | Completion tokens: 4 | Total: 10 | Cost: $0.0100" in status
    assert global_state.ACTIVE_USAGE_TRACKER is None
    assert global_state.LAST_USAGE_SUMMARY["total_tokens"] == 10
    assert json.loads((tmp_path / "reports/run.json").read_text())["calls"] == 1
    for key in ("MAX_TOKENS_BUDGET", "MAX_COST_USD", "BUDGET_WARN_RATIO", "TOKEN_USAGE_LOG", "TOKEN_USAGE_REPORT_PATH"):
        assert web["is_api_related"](key)


def test_dispatch_paper_mode_uses_a_fresh_tracker_and_saves_breach(runners, monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_TOKENS_BUDGET", "10")
    monkeypatch.setenv("TOKEN_USAGE_REPORT_PATH", str(tmp_path / "paper.jsonl"))
    trackers = []

    async def writing(*_):
        tracker = get_active_tracker()
        trackers.append(tracker)
        tracker.record_response(RESPONSE, model="gpt-4o-mini", source="Paper Agent")

    monkeypatch.setattr(sys.modules["paper_agent"].writing, "writing", writing)
    for _ in range(2):
        with pytest.raises(BudgetExceededError):
            launcher.main_ai_researcher("", "", launcher.PAPER_MODE)
        assert global_state.ACTIVE_USAGE_TRACKER is None
        assert global_state.LAST_USAGE_SUMMARY["by_source"]["Paper Agent"]["calls"] == 1
    assert trackers[0] is not trackers[1]
    assert len((tmp_path / "paper.jsonl").read_text().splitlines()) == 2


def test_webui_shows_live_usage_while_worker_is_running(web, runners, monkeypatch):
    plan, _ = runners
    recorded, finish = Event(), Event()

    def run(*_):
        get_active_tracker().record_response(RESPONSE, model="offline", cost_usd=0.005)
        recorded.set()
        assert finish.wait(timeout=5)
        return "Result"

    plan.side_effect = run
    monkeypatch.setitem(web, "get_latest_logs", lambda state, offset, **_: (state, offset))
    updates = web["process_with_live_logs"]("idea", "references", launcher.DETAILED_IDEA_MODE)
    try:
        assert "Processing..." in next(updates)[0]
        assert recorded.wait(timeout=5)
        live = next(updates)[0]
        assert "Processing... | Prompt tokens: 6" in live
        assert "Cost: $0.0050" in live
    finally:
        finish.set()
        terminal = next(updates)[0]
        updates.close()
    assert "Successfully completed | Prompt tokens: 6" in terminal
    assert global_state.ACTIVE_USAGE_TRACKER is None


@pytest.mark.parametrize(("source", "relative_path"), [
    ("file_surfer", "research_agent/inno/tools/file_surfer_tool.py"),
    ("workflow_designer", "research_agent/inno/workflow/utils.py"),
])
def test_auxiliary_completions_obey_budget(monkeypatch, source, relative_path):
    response = SimpleNamespace(
        usage=RESPONSE["usage"],
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"nodes": [], "edges": []}'))],
    )
    complete = Mock(return_value=response)
    stub(monkeypatch, "litellm", completion=complete)
    stub(monkeypatch, "research_agent.inno.workflow.flowgraph", Graph=object)
    stub(monkeypatch, "research_agent.inno.environment.markdown_browser", RequestsMarkdownBrowser=object)
    stub(monkeypatch, "research_agent.inno.registry", register_tool=lambda _: lambda tool: tool)
    stub(monkeypatch, "research_agent.inno.types", Result=SimpleNamespace)
    module = runpy.run_path(str(ROOT / relative_path))
    if source == "file_surfer":
        tool = module["question_answer_on_whole_page"]
        args = (SimpleNamespace(retrieve_on_page=lambda _: "Paper text"), "Question")
    else:
        tool = module["complete_workflow"]
        args = ({"nodes": [], "edges": []}, "Description")
    tracker = TokenBudgetTracker(BudgetConfig(max_tokens=15))
    with use_tracker(tracker):
        assert tool(*args)
        with pytest.raises(BudgetExceededError):
            tool(*args)
        with pytest.raises(BudgetExceededError):
            tool(*args)
    assert complete.call_count == 2
    assert tracker.snapshot()["by_source"][source]["calls"] == 2


def test_unpriced_model_warns_under_cost_budget():
    warned = Mock()
    tracker = TokenBudgetTracker(
        BudgetConfig(max_cost_usd=2.0, log_each_call=False),
        on_warning=warned,
        env={},
    )
    tracker.record_usage(
        model="unpriced-custom-model",
        source="codex",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
    )
    tracker.record_usage(
        model="unpriced-custom-model",
        source="codex",
        prompt_tokens=100,
        completion_tokens=50,
        total_tokens=150,
    )
    assert warned.call_count == 1
    assert "unpriced model 'unpriced-custom-model'" in warned.call_args.args[0]
    assert "MODEL_COST_PER_1M_INPUT" in warned.call_args.args[0]
    status = tracker.format_status_bar()
    assert "Cost: $0.0000 (2 unpriced)" in status
    assert "Cost budget: $2.0000 (0% used; unpriced calls excluded)" in status

import argparse
import asyncio
import os
from pathlib import Path

from dotenv import load_dotenv

import global_state
from research_agent.inno.environment.local_sandbox import VALID_EXECUTION_MODES
from research_agent.token_budget import (
    BudgetConfig,
    TokenBudgetTracker,
    add_budget_arguments,
    budget_env_with_overrides,
    track_usage_run,
)


PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"
DEFAULT_CATEGORY = "vq"
DEFAULT_INSTANCE_ID = "one_layer_vq"
DETAILED_IDEA_MODE = "Detailed Idea Description"
REFERENCE_IDEA_MODE = "Reference-Based Ideation"
PAPER_MODE = "Paper Generation Agent"


def normalize_mode(mode):
    return DETAILED_IDEA_MODE if mode == "Method Design" else mode


def init_ai_researcher():
    a = 1


def get_args_research(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--instance_path", type=str, default="benchmark/final/vq/one_layer_vq.json")
    parser.add_argument("--container_name", type=str, default="paper_eval")
    parser.add_argument("--task_level", type=str, default="task1")
    parser.add_argument("--model", type=str, default="gpt-4o-2024-08-06")
    parser.add_argument("--workplace_name", type=str, default="workplace")
    parser.add_argument("--execution_mode", choices=VALID_EXECUTION_MODES, default="docker")
    parser.add_argument("--cache_path", type=str, default="cache")
    parser.add_argument("--port", type=int, default=12345)
    parser.add_argument("--max_iter_times", type=int, default=0)
    parser.add_argument("--category", type=str, default=DEFAULT_CATEGORY)
    add_budget_arguments(parser)
    args = parser.parse_args(argv)
    budget = BudgetConfig.from_env(budget_env_with_overrides(args))
    args.max_tokens_budget = budget.max_tokens
    args.max_cost_usd = budget.max_cost_usd
    args.usage_report = budget.report_path
    return args


def get_args_paper(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--research_field", type=str, default=os.getenv("CATEGORY") or DEFAULT_CATEGORY)
    parser.add_argument("--instance_id", type=str, default=os.getenv("INSTANCE_ID") or DEFAULT_INSTANCE_ID)
    return parser.parse_args(argv)


def _get_env_int(name, default):
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer. Check your .env or environment.") from error


def main_ai_researcher(input, reference, mode):
    if not global_state.RUN_LOCK.acquire(blocking=False):
        raise RuntimeError("Another research run is already in progress.")

    previous_dir = None
    tracker = None
    global_state.LAST_USAGE_SUMMARY = None
    cache_token = global_state.INTERACTIVE_CACHE.set(False)
    global_state.INIT_FLAG = global_state.START_FLAG = True
    try:
        previous_dir = Path.cwd()
        mode = normalize_mode(mode)
        load_dotenv(ENV_FILE)
        tracker = TokenBudgetTracker.from_env()
        with track_usage_run(tracker):
            return _run_mode(input, reference, mode)
    finally:
        try:
            if previous_dir is not None:
                os.chdir(previous_dir)
        finally:
            if tracker is not None:
                global_state.LAST_USAGE_SUMMARY = tracker.snapshot()
            global_state.INTERACTIVE_CACHE.reset(cache_token)
            global_state.INIT_FLAG = global_state.START_FLAG = False
            global_state.RUN_LOCK.release()


def _run_mode(input, reference, mode):
    match mode:
        case mode if mode in (DETAILED_IDEA_MODE, REFERENCE_IDEA_MODE):
            args = get_args_research([])
            args.category = os.getenv("CATEGORY") or DEFAULT_CATEGORY
            instance_id = os.getenv("INSTANCE_ID") or DEFAULT_INSTANCE_ID
            args.instance_path = str(PROJECT_DIR / "benchmark" / "final" / args.category / f"{instance_id}.json")
            args.task_level = os.getenv("TASK_LEVEL") or args.task_level
            args.container_name = os.getenv("CONTAINER_NAME") or args.container_name
            args.workplace_name = os.getenv("WORKPLACE_NAME") or args.workplace_name
            args.execution_mode = os.getenv("EXECUTION_MODE", "").strip() or args.execution_mode
            args.cache_path = os.getenv("CACHE_PATH") or args.cache_path
            args.port = _get_env_int("PORT", args.port)
            args.max_iter_times = _get_env_int("MAX_ITER_TIMES", args.max_iter_times)

            os.chdir(PROJECT_DIR / "research_agent")
            from research_agent.constant import COMPLETION_MODEL

            args.model = os.getenv("COMPLETION_MODEL") or COMPLETION_MODEL
            if mode == DETAILED_IDEA_MODE:
                from research_agent import run_infer_plan

                return run_infer_plan.main(args, input, reference)
            else:
                from research_agent import run_infer_idea

                return run_infer_idea.main(args, reference)
        case mode if mode == PAPER_MODE:
            os.chdir(PROJECT_DIR)
            from paper_agent import writing

            args = get_args_paper([])
            return asyncio.run(writing.writing(args.research_field, args.instance_id))
        case _:
            raise ValueError(f"Unsupported research mode {mode!r}.")

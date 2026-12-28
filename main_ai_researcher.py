import argparse
import asyncio
import logging
import os
from contextlib import closing, contextmanager
from pathlib import Path

from dotenv import dotenv_values

import global_state
from research_agent.harness import DEFAULT_HARNESS, resolve_harness_name
from research_agent.inno.environment.local_sandbox import (
    VALID_EXECUTION_MODES,
    resolve_execution_mode,
)
from research_agent.llm_config import DEFAULT_COMPLETION_MODEL
from research_agent.token_budget import (
    BudgetConfig,
    TokenBudgetTracker,
    add_budget_arguments,
    budget_env_with_overrides,
    track_usage_run,
)
from research_agent.workflow_config import (
    DEFAULT_CATEGORY,
    DEFAULT_INSTANCE_ID,
    DETAILED_IDEA_MODE,
    PAPER_MODE,
    REFERENCE_IDEA_MODE,
    resolve_research_harness,
    validate_selection,
)

PROJECT_DIR = Path(__file__).resolve().parent
ENV_FILE = PROJECT_DIR / ".env"


def normalize_mode(mode):
    return DETAILED_IDEA_MODE if mode == "Method Design" else mode


def get_args_research(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--instance_path", type=str, default="benchmark/final/vq/one_layer_vq.json"
    )
    parser.add_argument("--container_name", type=str, default="paper_eval")
    parser.add_argument("--task_level", type=str, default="task1")
    parser.add_argument("--model", type=str, default="gpt-4o-2024-08-06")
    parser.add_argument("--workplace_name", type=str, default="workplace")
    parser.add_argument(
        "--execution_mode", choices=VALID_EXECUTION_MODES, default="docker"
    )
    parser.add_argument("--cache_path", type=str, default="cache")
    parser.add_argument("--port", type=int, default=12345)
    parser.add_argument("--max_iter_times", type=int, default=0)
    parser.add_argument("--category", type=str, default=DEFAULT_CATEGORY)
    parser.add_argument("--harness", default=DEFAULT_HARNESS, type=resolve_harness_name)
    add_budget_arguments(parser)
    args = parser.parse_args(argv)
    budget = BudgetConfig.from_env(budget_env_with_overrides(args))
    args.max_tokens_budget = budget.max_tokens
    args.max_cost_usd = budget.max_cost_usd
    args.usage_report = budget.report_path
    return args


def get_args_paper(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--research_field", type=str, default=os.getenv("CATEGORY") or DEFAULT_CATEGORY
    )
    parser.add_argument(
        "--instance_id",
        type=str,
        default=os.getenv("INSTANCE_ID") or DEFAULT_INSTANCE_ID,
    )
    return parser.parse_args(argv)


def get_paper_selection(env):
    category = env.get("CATEGORY") or DEFAULT_CATEGORY
    instance = env.get("INSTANCE_ID") or DEFAULT_INSTANCE_ID
    validate_selection(category, instance)
    return argparse.Namespace(research_field=category, instance_id=instance)


@contextmanager
def _run_environment():
    settings = {
        key: value
        for key, value in dotenv_values(ENV_FILE).items()
        if value is not None and key not in os.environ
    }
    try:
        os.environ.update(settings)
        yield
    finally:
        for key in settings:
            os.environ.pop(key, None)


@contextmanager
def _paper_logging(log_path):
    if log_path is None:
        yield
        return
    logger = logging.getLogger("paper_agent")
    with closing(logging.FileHandler(log_path, encoding="utf-8")) as handler:
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)


def _get_env_int(name, default):
    value = os.getenv(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError as error:
        raise ValueError(
            f"{name} must be an integer. Check your .env or environment."
        ) from error


def main_ai_researcher(input, reference, mode, *, log_path=None):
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
        with _run_environment():
            tracker = TokenBudgetTracker.from_env()
            with track_usage_run(tracker):
                return _run_mode(input, reference, mode, log_path)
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


def _run_mode(input, reference, mode, log_path):
    match mode:
        case mode if mode in (DETAILED_IDEA_MODE, REFERENCE_IDEA_MODE):
            args = get_args_research([])
            args.harness = resolve_harness_name()
            args.harness = resolve_research_harness(args.harness)
            args.category = os.getenv("CATEGORY") or DEFAULT_CATEGORY
            instance_id = os.getenv("INSTANCE_ID") or DEFAULT_INSTANCE_ID
            validate_selection(args.category, instance_id)
            args.instance_path = str(
                PROJECT_DIR
                / "benchmark"
                / "final"
                / args.category
                / f"{instance_id}.json"
            )
            args.task_level = os.getenv("TASK_LEVEL") or args.task_level
            args.container_name = os.getenv("CONTAINER_NAME") or args.container_name
            args.workplace_name = os.getenv("WORKPLACE_NAME") or args.workplace_name
            args.execution_mode = resolve_execution_mode()
            args.cache_path = os.getenv("CACHE_PATH") or args.cache_path
            args.port = _get_env_int("PORT", args.port)
            args.max_iter_times = _get_env_int("MAX_ITER_TIMES", args.max_iter_times)
            args.log_path = str(log_path) if log_path is not None else None
            args.model = os.getenv("COMPLETION_MODEL") or DEFAULT_COMPLETION_MODEL

            os.chdir(PROJECT_DIR / "research_agent")
            if mode == DETAILED_IDEA_MODE:
                from research_agent import run_infer_plan

                return run_infer_plan.main(args, input, reference)
            else:
                from research_agent import run_infer_idea

                return run_infer_idea.main(args, reference)
        case mode if mode == PAPER_MODE:
            os.chdir(PROJECT_DIR)
            from paper_agent import writing

            args = get_paper_selection(os.environ)
            with _paper_logging(log_path):
                return asyncio.run(
                    writing.writing(args.research_field, args.instance_id)
                )
        case _:
            raise ValueError(f"Unsupported research mode {mode!r}.")

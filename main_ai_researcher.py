import argparse
import asyncio
import json
import logging
import os
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import mkdtemp

from dotenv.main import DotEnv

import global_state
from research_agent.checkpoints import (
    CheckpointStore,
    RequestCheckpointJournal,
    checkpoint_options,
    compute_run_fingerprint,
    new_run_id,
    use_request_journal,
)
from research_agent.harness import (
    DEFAULT_HARNESS,
    OrchestrationRequest,
    pipeline_stages,
    resolve_harness_name,
    run_harness_workflow,
)
from research_agent.inno.environment.local_sandbox import (
    VALID_EXECUTION_MODES,
    resolve_execution_mode,
)
from research_agent.llm_config import DEFAULT_COMPLETION_MODEL, resolve_cheep_model
from research_agent.token_budget import (
    BudgetConfig,
    BudgetExceededError,
    TokenBudgetTracker,
    add_budget_arguments,
    budget_env_with_overrides,
    get_active_tracker,
    track_usage_run,
)
from research_agent.workflow_config import (
    DEFAULT_CATEGORY,
    DEFAULT_INSTANCE_ID,
    DETAILED_IDEA_MODE,
    PAPER_MODE,
    REFERENCE_IDEA_MODE,
    harness_workflow_options,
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
def _run_environment(overrides=None):
    settings = {
        key: value
        for key, value in DotEnv(ENV_FILE, override=False, encoding="utf-8")
        .dict()
        .items()
        if value is not None and key not in os.environ
    }
    settings.update(overrides or {})
    previous = {key: os.environ.get(key) for key in settings}
    try:
        os.environ.update(settings)
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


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


def main_ai_researcher(
    input,
    reference,
    mode,
    *,
    log_path=None,
    saved_request=None,
    env_overrides=None,
):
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
        if mode == PAPER_MODE:
            global_state.LAST_PAPER_PDF = None
            # A failed attempt may leave an older PDF in the legacy output directory.
            global_state.PAPER_FALLBACK_AVAILABLE = False
        with _run_environment(env_overrides):
            tracker = TokenBudgetTracker.from_env()
            with track_usage_run(tracker):
                result = _run_mode(input, reference, mode, log_path, saved_request)
        if mode == PAPER_MODE:
            global_state.PAPER_FALLBACK_AVAILABLE = True
        return result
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


def _run_mode(input, reference, mode, log_path, saved_request=None):
    match mode:
        case mode if mode in (DETAILED_IDEA_MODE, REFERENCE_IDEA_MODE):
            args = get_args_research([])
            requested_harness = resolve_harness_name()
            args.harness = resolve_research_harness(requested_harness)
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
            checkpoint = checkpoint_options(os.environ)
            if saved_request is not None:
                args.instance_path = saved_request["instance_path"]
            if args.harness != DEFAULT_HARNESS:
                return _run_external(
                    args, instance_id, input, reference, mode, log_path, requested_harness,
                    checkpoint, saved_request,
                )

            args.container_name = os.getenv("CONTAINER_NAME") or args.container_name
            args.workplace_name = os.getenv("WORKPLACE_NAME") or args.workplace_name
            args.execution_mode = resolve_execution_mode()
            args.cache_path = os.getenv("CACHE_PATH") or args.cache_path
            args.port = _get_env_int("PORT", args.port)
            args.max_iter_times = _get_env_int("MAX_ITER_TIMES", args.max_iter_times)
            args.log_path = str(log_path) if log_path is not None else None
            args.model = os.getenv("COMPLETION_MODEL") or DEFAULT_COMPLETION_MODEL

            if checkpoint:
                return _run_checkpointed_builtin(args, instance_id, input, reference, mode, checkpoint)
            return _run_builtin(args, input, reference, mode)
        case mode if mode == PAPER_MODE:
            os.chdir(PROJECT_DIR)
            args = get_paper_selection(os.environ)
            requested_harness = resolve_harness_name()
            effective_harness = resolve_research_harness(requested_harness)
            if effective_harness != DEFAULT_HARNESS:
                return _run_external_paper(
                    args.research_field,
                    args.instance_id,
                    requested_harness,
                    log_path=log_path,
                )

            from paper_agent import writing

            with _paper_logging(log_path):
                pdf = asyncio.run(
                    writing.writing(args.research_field, args.instance_id)
                )
            if isinstance(pdf, (str, Path)):
                global_state.LAST_PAPER_PDF = str(pdf)
            return pdf
        case _:
            raise ValueError(f"Unsupported research mode {mode!r}.")


def _run_builtin(args, idea, references, mode):
    os.chdir(PROJECT_DIR / "research_agent")
    if mode == DETAILED_IDEA_MODE:
        from research_agent import run_infer_plan

        return run_infer_plan.main(args, idea, references)
    from research_agent import run_infer_idea

    return run_infer_idea.main(args, references)


def _run_checkpointed_builtin(args, instance_id, idea, references, mode, checkpoint):
    tracker = get_active_tracker()
    directory = checkpoint["checkpoint_dir"]
    run_id = checkpoint["run_id"] or new_run_id(args.category, instance_id)
    resume = checkpoint["resume"]
    store = CheckpointStore(directory, create=not resume)
    instance_path = Path(args.instance_path).expanduser().absolute()
    instance = json.loads(instance_path.read_text(encoding="utf-8"))
    request = {
        "mode": mode,
        "category": args.category,
        "instance_id": instance_id,
        "instance_path": instance_path,
        "harness": DEFAULT_HARNESS,
        "task_level": args.task_level,
        "idea": idea,
        "references": references,
        "stages": [],
        "execution_mode": args.execution_mode,
        "builtin_settings": {
            "COMPLETION_MODEL": args.model,
            "CHEEP_MODEL": resolve_cheep_model(),
            "LLM_PROVIDER": os.getenv("LLM_PROVIDER") or "",
            "SEARCH_PROVIDER": os.getenv("SEARCH_PROVIDER") or "",
            "WORKPLACE_NAME": args.workplace_name,
            "CONTAINER_NAME": args.container_name,
            "CACHE_PATH": args.cache_path,
            "PORT": args.port,
            "MAX_ITER_TIMES": args.max_iter_times,
        },
    }
    validate_selection(args.workplace_name)
    fingerprint = compute_run_fingerprint({
        **request,
        "benchmark": instance,
    })
    local_root = os.getenv("LOCAL_ROOT", "").strip()
    root = (
        Path(local_root).expanduser().resolve()
        if local_root
        else (PROJECT_DIR / "research_agent" / "workplace_paper").resolve()
    )
    workplace = (
        root / "checkpoints" / args.category / instance_id / f"run-{os.urandom(8).hex()}"
    )
    with store.run_lease(
        run_id, fingerprint, request=request, workplace=workplace, resume=resume,
    ) as token:
        if resume:
            saved = store.get_run(run_id)
            if saved["usage"] is not None:
                tracker.seed_from_snapshot(saved["usage"])
            if saved["status"] == "completed":
                return saved["metadata"].get("output")
            workplace = Path(saved["workplace"])

        args.checkpoint_workplace = str(workplace)
        args.container_name = f"{args.container_name}_{workplace.name}"
        args.cache_path = str(workplace / Path(args.cache_path).name)
        store.save_progress(run_id, token, status="running", usage=tracker.snapshot())
        journal = RequestCheckpointJournal(store, run_id, token)
        try:
            with use_request_journal(journal):
                output = _run_builtin(args, idea, references, mode)
            journal.ensure_replayed()
        except BaseException as error:
            status = "budget_exceeded" if isinstance(error, BudgetExceededError) else "failed"
            store.save_progress(run_id, token, status=status, usage=tracker.snapshot(),
                                metadata={"error": str(error)})
            raise
        store.save_progress(
            run_id, token, status="completed", usage=tracker.snapshot(),
            metadata={"output": output} if isinstance(output, str) else None,
        )
        return output


def _run_external(args, instance_id, idea, references, mode, log_path, harness,
                  checkpoint, saved_request):
    if saved_request is None:
        options = harness_workflow_options(os.environ)
        reuse_session = True
    else:
        options = {
            "stages": tuple(saved_request["stages"]),
            "extra_skill_dirs": tuple(map(Path, saved_request["extra_skill_dirs"])),
            "attach_mcp": saved_request["attach_mcp"],
            "allow_mcp_exec": saved_request["allow_mcp_exec"],
        }
        reuse_session = saved_request["reuse_session"]
    pipeline_stages(mode, options["stages"])
    execution_mode = resolve_execution_mode(os.getenv("EXECUTION_MODE", "").strip() or "local")
    local_root = os.getenv("LOCAL_ROOT", "").strip()
    root = (
        Path(local_root).expanduser().resolve()
        if local_root
        else (PROJECT_DIR / "research_agent" / "workplace_paper").resolve()
    )
    workplace = root
    if not checkpoint.get("resume"):
        workplace_name = os.getenv("WORKPLACE_NAME") or args.workplace_name
        try:
            validate_selection(workplace_name)
        except ValueError:
            raise ValueError("WORKPLACE_NAME must be a simple name without path separators.") from None
        parent = (root / "harness" / args.category / instance_id / workplace_name).resolve()
        if not parent.is_relative_to(root):
            raise ValueError("The harness workspace must stay inside the workspace root.")
        if checkpoint:
            workplace = parent / f"run-{os.urandom(8).hex()}"
        else:
            parent.mkdir(parents=True, exist_ok=True)
            workplace = Path(mkdtemp(prefix="run-", dir=parent))
    request = OrchestrationRequest(
        mode=saved_request["mode"] if saved_request is not None else mode,
        category=args.category,
        instance_id=instance_id,
        instance_path=Path(args.instance_path),
        workplace_root=workplace,
        task_level=args.task_level,
        idea=idea,
        references=references,
        harness=harness,
        execution_mode=execution_mode,
        log_path=Path(log_path) if log_path is not None else None,
        reuse_session=reuse_session,
        **options,
        **checkpoint,
    )
    result = run_harness_workflow(request)
    if not result.ok:
        stage = result.metadata["failed_stage"]
        detail = result.metadata["error"]
        raise RuntimeError(f"{result.harness} failed during the {stage} stage: {detail}")
    if _env_truthy("RUN_GENERATE_PAPER"):
        paper_pdf = _run_external_paper(
            args.category,
            instance_id,
            harness,
            log_path=log_path,
            workspace_override=Path(result.workplace),
        )
        return f"{result.final_output}\n\nPaper PDF: {paper_pdf}" if result.final_output else f"Paper PDF: {paper_pdf}"
    return result.final_output


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _run_external_paper(
    category: str,
    instance_id: str,
    harness: str,
    *,
    log_path=None,
    workspace_override: Path | None = None,
) -> Path:
    from paper_agent.harness_paper import (
        PaperGenerationRequest,
        generate_paper_with_harness,
        parse_repair_attempts,
        resolve_paper_workspace,
    )

    options = harness_workflow_options(os.environ)
    local_root_raw = os.getenv("LOCAL_ROOT", "").strip()
    local_root = Path(local_root_raw).expanduser().resolve() if local_root_raw else None
    workspace_raw = os.getenv("PAPER_WORKSPACE", "").strip()
    checkpoint_dir_raw = os.getenv("CHECKPOINT_DIR", "").strip()
    run_id = os.getenv("PAPER_RUN_ID", "").strip() or None
    workspace = resolve_paper_workspace(
        workspace=workspace_override or (Path(workspace_raw) if workspace_raw else None),
        run_id=run_id if workspace_override is None else None,
        checkpoint_dir=Path(checkpoint_dir_raw) if checkpoint_dir_raw else None,
        category=category,
        instance_id=instance_id,
        local_root=local_root,
        project_root=PROJECT_DIR,
    )
    output_dir_raw = os.getenv("PAPER_OUTPUT_DIR", "").strip()
    output_dir = (
        Path(output_dir_raw).expanduser().resolve()
        if output_dir_raw
        else (workspace / "paper").resolve()
    )
    publish_pdf_path = None
    if not output_dir_raw and not local_root_raw:
        publish_pdf_path = (
            PROJECT_DIR
            / category
            / "target_sections"
            / "_".join(instance_id.lower().split())
            / "iclr2025_conference.pdf"
        )
    max_repairs = parse_repair_attempts(os.getenv("PAPER_MAX_REPAIR_ATTEMPTS"))
    request = PaperGenerationRequest(
        workspace=workspace,
        output_dir=output_dir,
        harness=harness,
        category=category,
        instance_id=instance_id,
        max_repair_attempts=max_repairs,
        attach_mcp=options["attach_mcp"],
        allow_mcp_exec=options["allow_mcp_exec"],
        extra_skill_dirs=options["extra_skill_dirs"],
        log_path=Path(log_path) if log_path is not None else None,
        publish_pdf_path=publish_pdf_path,
    )
    result = generate_paper_with_harness(request)
    if not result.ok:
        detail = result.metadata.get("error") or result.compile_step or "LaTeX compilation failed"
        raise RuntimeError(f"{result.harness} paper generation failed: {detail}")
    assert result.pdf_path is not None
    global_state.LAST_PAPER_PDF = result.pdf_path
    return Path(result.pdf_path)

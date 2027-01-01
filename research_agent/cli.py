"""Command-line interface for research, paper generation, and the WebUI."""

import argparse
import json
import os
import platform
import re
import shutil
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib import metadata, util
from pathlib import Path

from research_agent.checkpoints import (
    CheckpointError,
    CheckpointNotFoundError,
    CheckpointStore,
    checkpoint_options,
    validate_run_id,
)
from research_agent.diagnostics import credential_pattern as _credential_pattern
from research_agent.diagnostics import redact as _redact
from research_agent.harness import (
    DEFAULT_HARNESS,
    HarnessConfig,
    HarnessUnavailableError,
    create_harness,
    detect_external_harness_binaries,
    list_harnesses,
    pipeline_stages,
    summarize_harness_config,
)
from research_agent.workflow_config import (
    DEFAULT_CATEGORY,
    DEFAULT_INSTANCE_ID,
    DETAILED_IDEA_MODE,
    PAPER_MODE,
    REFERENCE_IDEA_MODE,
    harness_workflow_options,
    validate_selection,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXTRAS = ("gradio", "playwright", "chromadb", "matplotlib", "litellm", "openai")
TOOLS = ("git", "docker", "pdflatex", "bibtex", "uv")
LATEX_TOOLS = ("pdflatex", "bibtex")
TASK_LEVELS = ("task1", "task2")
RUN_MODES = {
    "plan": DETAILED_IDEA_MODE,
    "idea": REFERENCE_IDEA_MODE,
    "detailed": DETAILED_IDEA_MODE,
    "reference": REFERENCE_IDEA_MODE,
}
WORKFLOW_SETTINGS = {
    "harness": "AGENT_HARNESS",
    "stages": "HARNESS_STAGES",
    "skills_dir": "HARNESS_SKILLS_DIR",
    "allow_mcp_exec": "HARNESS_MCP_ALLOW_EXEC",
    "no_mcp": "HARNESS_ATTACH_MCP",
    "paper": "RUN_GENERATE_PAPER",
    "paper_workspace": "PAPER_WORKSPACE",
    "paper_output_dir": "PAPER_OUTPUT_DIR",
    "paper_run_id": "PAPER_RUN_ID",
    "max_repair_attempts": "PAPER_MAX_REPAIR_ATTEMPTS",
    "category": "CATEGORY",
    "instance_id": "INSTANCE_ID",
    "model": "COMPLETION_MODEL",
    "provider": "LLM_PROVIDER",
    "task_level": "TASK_LEVEL",
    "execution_mode": "EXECUTION_MODE",
    "search_provider": "SEARCH_PROVIDER",
    "workplace_name": "WORKPLACE_NAME",
    "container_name": "CONTAINER_NAME",
    "port": "PORT",
    "cache_path": "CACHE_PATH",
    "max_iter_times": "MAX_ITER_TIMES",
    "max_tokens_budget": "MAX_TOKENS_BUDGET",
    "max_cost_usd": "MAX_COST_USD",
    "usage_report": "TOKEN_USAGE_REPORT_PATH",
    "checkpoint_dir": "CHECKPOINT_DIR",
    "run_id": "CHECKPOINT_RUN_ID",
    "resume": "RESUME_RUN",
}


class CLIError(ValueError):
    """An actionable input or configuration error safe for display."""


class _CredentialSafeParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        try:
            _, credentials = _read_environment()
        except CLIError:
            credentials = _credential_pattern(os.environ)
        super().error(_redact(message, credentials))


def package_version() -> str:
    try:
        return metadata.version("ai-researcher")
    except metadata.PackageNotFoundError:
        try:
            import tomllib

            with (PROJECT_ROOT / "pyproject.toml").open("rb") as stream:
                return tomllib.load(stream)["project"]["version"]
        except (ImportError, OSError, ValueError, KeyError):
            return "0.3.0"


def command_parser(prog: str, description: str) -> argparse.ArgumentParser:
    parser = _CredentialSafeParser(prog=prog, description=description)
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {package_version()}"
    )
    return parser


def dispatch(parser: argparse.ArgumentParser, argv: Sequence[str] | None) -> int:
    try:
        args = parser.parse_args(argv)
    except SystemExit as error:
        return int(error.code)
    try:
        return args.handler(args)
    except CLIError as error:
        print(f"{parser.prog}: {error}", file=sys.stderr)
        return 2


def _read_environment() -> tuple[dict[str, str], re.Pattern | None]:
    """Read repository defaults with shell precedence and no process changes."""
    env_file = PROJECT_ROOT / ".env"
    if not env_file.is_file():
        return dict(os.environ), _credential_pattern(os.environ)

    try:
        from dotenv.main import DotEnv

        defaults = {
            name: value
            for name, value in DotEnv(env_file, override=False, encoding="utf-8")
            .dict()
            .items()
            if value is not None
        }
    except (ImportError, OSError, UnicodeError):
        raise CLIError(
            "Could not load the project .env file. Check its encoding, permissions and python-dotenv."
        ) from None
    return {**defaults, **os.environ}, _credential_pattern(defaults, os.environ)


@contextmanager
def temporary_environment(overrides: Mapping[str, str]) -> Iterator[None]:
    original = os.environ.copy()
    try:
        os.environ.update(overrides)
        yield
    finally:
        for name in os.environ.keys() - original.keys():
            del os.environ[name]
        os.environ.update(original)


def print_report(report: dict, *, as_json: bool, title: str) -> None:
    if as_json:
        print(json.dumps(report, indent=2))
        return
    print(title)
    for name, value in report.items():
        if isinstance(value, dict):
            print(f"  {name}:")
            for field, item in value.items():
                print(f"    {field}: {_display(item)}")
        else:
            print(f"  {name}: {_display(value)}")


def _display(value) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _installed(package: str) -> bool:
    try:
        return util.find_spec(package) is not None
    except (ImportError, ValueError):
        return False


def _tools(names: Sequence[str]) -> dict[str, bool]:
    return {name: shutil.which(name) is not None for name in names}


def _llm_check(env: Mapping[str, str], *, check_key: bool = True) -> dict:
    from research_agent.llm_config import is_local_provider, summarize_provider_config

    try:
        summary = summarize_provider_config(env)
        missing_key = (
            check_key
            and not summary["api_key_configured"]
            and not is_local_provider(summary["provider"], summary["api_base"])
        )
    except ValueError:
        return {
            "status": "error",
            "message": "Check LLM_PROVIDER and the configured LLM API base URL.",
        }
    if missing_key:
        return {
            "status": "error",
            **summary,
            "message": "Configure LLM_API_KEY or the selected provider's API key.",
        }
    return {"status": "ok", **summary}


def _search_config(env: Mapping[str, str]) -> dict:
    try:
        from research_agent.search_providers import summarize_search_config
    except ImportError:
        return {
            "status": "error",
            "message": "Install the core AI-Researcher dependencies to check search.",
        }

    summary = summarize_search_config(env)
    provider = summary["provider"]
    result = {
        "status": "ok",
        "configured_provider": provider,
        "resolved_chain": summary["resolved_chain"],
        "api_key_configured": summary["api_key_configured"],
    }
    if provider == "invalid":
        result.update(
            status="error",
            message="Set SEARCH_PROVIDER to a supported provider or chain.",
        )
    return result


def _sandbox_check(env: Mapping[str, str], *, check_docker: bool) -> dict:
    from research_agent.inno.environment.local_sandbox import summarize_sandbox_config

    try:
        summary = summarize_sandbox_config(check_docker=check_docker, env=env)
    except ValueError as error:
        return {"status": "error", "message": f"Check EXECUTION_MODE. {error}"}
    result = {"status": "ok", "docker_available": None, **summary}
    if (
        summary["configured_mode"] == "docker"
        and summary.get("docker_available") is False
    ):
        result.update(
            status="error", message="Start Docker or set EXECUTION_MODE=local."
        )
    return result


def _harness_check(env: Mapping[str, str]) -> dict:
    try:
        summary = summarize_harness_config(env)
    except ValueError as error:
        return {"status": "error", "message": f"Check AGENT_HARNESS and the harness settings. {error}"}

    result = {"status": "ok", **summary}
    if summary["effective_harness"] is None:
        result.update(
            status="error",
            message="The configured harness is unavailable. Use ai-researcher harness list to check adapters.",
        )
    return result


def _budget_check(env: Mapping[str, str]) -> dict:
    try:
        from research_agent.token_budget import summarize_budget_config

        return {"status": "ok", **summarize_budget_config(env)}
    except ImportError:
        return {
            "status": "error",
            "message": "Could not load the budget configuration. Check the Python version.",
        }
    except ValueError as error:
        return {"status": "error", "message": str(error)}


def _list_harnesses(args: argparse.Namespace) -> int:
    env, credentials = _read_environment()
    try:
        adapters = list_harnesses(env)
    except ValueError as error:
        raise CLIError(_redact(str(error), credentials)) from None
    report = {"registered_harnesses": adapters, "detected_binaries": detect_external_harness_binaries(env)}
    print_report(_redact(report, credentials), as_json=args.json, title="AI-Researcher harnesses")
    return 0


def _doctor(args: argparse.Namespace) -> int:
    python_ok = sys.version_info >= (3, 11)
    runtime = {
        "status": "ok" if python_ok else "error",
        "python_version": platform.python_version(),
        "python_supported": python_ok,
        "package_version": package_version(),
        "project_root": str(PROJECT_ROOT),
        "env_file_present": (PROJECT_ROOT / ".env").is_file(),
    }
    if not python_ok:
        runtime["message"] = "Upgrade to Python 3.11 or later."
    try:
        env, credentials = _read_environment()
    except CLIError as error:
        env = dict(os.environ)
        credentials = _credential_pattern(env)
        runtime.update(status="error", message=str(error))

    report = {
        "runtime": runtime,
        "llm": _llm_check(env),
        "search": _search_config(env),
        "sandbox": _sandbox_check(env, check_docker=args.check_docker),
        "budget": _budget_check(env),
        "harness": _harness_check(env),
        "extras": {package: _installed(package) for package in EXTRAS},
        "tools": _tools(TOOLS),
    }
    if env.get("CHECKPOINT_DIR", "").strip():
        try:
            checkpoint = checkpoint_options(env)
            directory = checkpoint["checkpoint_dir"]
            report["checkpoints"] = {
                "status": "ok", "directory": str(directory),
                "database_exists": (directory / "checkpoints.sqlite3").is_file(),
            }
        except (OSError, ValueError) as error:
            report["checkpoints"] = {"status": "error", "message": str(error)}
    print_report(
        _redact(report, credentials), as_json=args.json, title="AI-Researcher doctor"
    )
    return int(
        args.strict
        and any(section.get("status") == "error" for section in report.values())
    )


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be an integer between 1 and 65535")
    return port


def _mode(value: str) -> str:
    aliases = {DETAILED_IDEA_MODE.lower(): "plan", REFERENCE_IDEA_MODE.lower(): "idea"}
    normalized = value.strip().lower()
    return aliases.get(normalized, normalized)


def _add_dry_run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run", action="store_true", help="Validate and print the resolved plan."
    )
    parser.add_argument(
        "--json", action="store_true", help="Print the dry-run plan as JSON."
    )


def _add_workflow_arguments(
    parser: argparse.ArgumentParser, *, paper: bool = False
) -> None:
    category_flags = ("--category", "--research-field") if paper else ("--category",)
    parser.add_argument(
        *category_flags, help="Research category (CATEGORY, default: vq)."
    )
    parser.add_argument(
        "--instance-id", help="Research instance (INSTANCE_ID, default: one_layer_vq)."
    )
    parser.add_argument("--model", help="Set COMPLETION_MODEL for this run.")
    parser.add_argument("--provider", help="Set LLM_PROVIDER for this run.")
    _add_budget_and_log_arguments(parser)
    _add_dry_run_options(parser)


def _add_budget_and_log_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--max-tokens-budget", help="Run token limit (0 disables it).")
    parser.add_argument("--max-cost-usd", help="Run cost limit in USD (0 disables it).")
    parser.add_argument("--usage-report", help="Write a JSON or JSONL usage report.")
    parser.add_argument("--log-path", help="Write the workflow log to this file.")


def add_paper_arguments(parser: argparse.ArgumentParser) -> None:
    _add_workflow_arguments(parser, paper=True)
    _add_checkpoint_directory(parser)
    parser.add_argument(
        "--harness",
        help="Set AGENT_HARNESS for paper generation (builtin by default).",
    )
    parser.add_argument(
        "--workspace",
        dest="paper_workspace",
        type=Path,
        help="Source research workspace for external harness paper generation (PAPER_WORKSPACE).",
    )
    parser.add_argument(
        "--run-id",
        dest="paper_run_id",
        help="Checkpoint run ID whose workspace should be used for paper generation (PAPER_RUN_ID).",
    )
    parser.add_argument(
        "--output-dir",
        dest="paper_output_dir",
        type=Path,
        help="Directory for generated LaTeX sources and PDF (PAPER_OUTPUT_DIR).",
    )
    parser.add_argument(
        "--max-repair-attempts",
        type=int,
        default=None,
        help="Maximum LaTeX compile self-repair attempts (0-5, default: 2).",
    )
    parser.add_argument(
        "--skills-dir",
        help="Add a directory of workflow SKILL.md files.",
    )
    parser.add_argument(
        "--allow-mcp-exec",
        action="store_true",
        default=None,
        help="Enable host command execution through the scientific MCP server.",
    )
    parser.add_argument(
        "--no-mcp",
        action="store_true",
        default=None,
        help="Disable automatic scientific MCP server attachment.",
    )
    parser.set_defaults(handler=run_paper)


def _add_run_arguments(parser: argparse.ArgumentParser) -> None:
    from research_agent.inno.environment.local_sandbox import VALID_EXECUTION_MODES

    _add_workflow_arguments(parser)
    _add_checkpoint_directory(parser)
    parser.add_argument("--run-id", help="Name the checkpoint run (CHECKPOINT_RUN_ID).")
    parser.add_argument("--resume", action="store_true", default=None, help="Resume the selected run.")
    parser.add_argument("--harness", help="Set AGENT_HARNESS for this run (builtin by default).")
    parser.add_argument("--stages", help="Comma-separated workflow stages for an external harness.")
    parser.add_argument("--skills-dir", help="Add a directory of workflow SKILL.md files.")
    parser.add_argument(
        "--allow-mcp-exec", action="store_true", default=None,
        help="Enable host command execution through the scientific MCP server.",
    )
    parser.add_argument(
        "--no-mcp", action="store_true", default=None,
        help="Disable automatic scientific MCP server attachment.",
    )
    parser.add_argument(
        "--paper", action="store_true", default=None,
        help="Also draft and compile a LaTeX paper PDF after an external harness run.",
    )
    parser.add_argument(
        "--paper-output-dir", type=Path,
        help="Output directory for the generated LaTeX paper when --paper is set.",
    )
    parser.add_argument(
        "--max-repair-attempts", type=int, default=None,
        help="Maximum LaTeX compile self-repair attempts when --paper is set (0-5, default: 2).",
    )
    parser.add_argument(
        "--mode",
        choices=RUN_MODES,
        default="plan",
        type=_mode,
        help="Use plan or detailed to implement an idea, or idea or reference to develop one from papers (default: plan).",
    )
    for name in ("idea", "references"):
        inputs = parser.add_mutually_exclusive_group()
        inputs.add_argument(
            f"--{name}",
            help=f"Provide {name} as text. Defaults to the selected benchmark.",
        )
        inputs.add_argument(
            f"--{name}-file", type=Path, help="Read UTF-8 text from a file."
        )
    parser.add_argument("--task-level", choices=TASK_LEVELS)
    parser.add_argument("--execution-mode", choices=VALID_EXECUTION_MODES)
    parser.add_argument("--search-provider")
    parser.add_argument("--workplace-name")
    parser.add_argument("--container-name")
    parser.add_argument("--port", type=_port)
    parser.add_argument("--cache-path")
    parser.add_argument("--max-iter-times", type=int)
    parser.set_defaults(handler=_run)


def _workflow_plan(
    args: argparse.Namespace, environment: tuple[dict[str, str], re.Pattern | None] | None = None,
) -> tuple[dict[str, str], re.Pattern | None, dict]:
    from research_agent.token_budget import summarize_budget_config

    env, credentials = _read_environment() if environment is None else environment
    for option, setting in WORKFLOW_SETTINGS.items():
        value = getattr(args, option, None)
        if value is not None:
            if isinstance(value, bool):
                value = str(not value if option == "no_mcp" else value).lower()
            env[setting] = str(value)
    category = env.get("CATEGORY") or DEFAULT_CATEGORY
    instance_id = env.get("INSTANCE_ID") or DEFAULT_INSTANCE_ID
    try:
        validate_selection(category, instance_id)
        budget = summarize_budget_config(env)
    except ValueError as error:
        raise CLIError(str(error)) from None

    llm = _llm_check(env, check_key=False)
    if llm["status"] == "error":
        raise CLIError(llm["message"])
    log_path = (
        str(Path(args.log_path).expanduser().absolute()) if args.log_path else None
    )
    return (
        env,
        credentials,
        {
            "category": category,
            "instance_id": instance_id,
            "model": llm["completion_model"],
            "provider": llm["provider"],
            "budget": budget,
            "log_path": log_path,
        },
    )


def _read_input(value: str | None, path: Path | None, label: str) -> str | None:
    if path is not None:
        try:
            value = path.expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            raise CLIError(f"Could not read --{label}-file as UTF-8.") from None
    if value is not None and not value.strip():
        raise CLIError(f"--{label} or --{label}-file must contain non-empty text.")
    return value


def _run(args: argparse.Namespace) -> int:
    from research_agent.inno.environment.local_sandbox import resolve_execution_mode
    from research_agent.skills import discover_skills

    env, credentials, plan = _workflow_plan(args)
    mode = RUN_MODES[args.mode]
    try:
        checkpoint = checkpoint_options(env)
        options = harness_workflow_options(env)
        specs = pipeline_stages(mode, options["stages"])
        harness = HarnessConfig.from_env(env)
        adapter = create_harness(harness.harness, config=harness, env=env)
        external = adapter.name != DEFAULT_HARNESS
        generate_paper = (
            env.get("RUN_GENERATE_PAPER", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if generate_paper and not external:
            raise ValueError(
                "--paper requires an external harness (for example, --harness codex); "
                "for builtin runs, follow up with 'ai-researcher paper'."
            )
        if generate_paper:
            from paper_agent.harness_paper import parse_repair_attempts

            paper_repairs = parse_repair_attempts(env.get("PAPER_MAX_REPAIR_ATTEMPTS"))
        else:
            paper_repairs = None
        if args.dry_run:
            if checkpoint:
                directory = checkpoint["checkpoint_dir"]
                plan.update({**checkpoint, "checkpoint_dir": str(directory)})
                if checkpoint["resume"]:
                    saved = CheckpointStore(directory, credentials=credentials, create=False).get_run(
                        checkpoint["run_id"],
                    )
                    plan.update(workplace=saved["workplace"], next_stage=_next_stage(saved))
            selected = specs if external else ()
            skills = discover_skills(options["extra_skill_dirs"]) if external else ()
            plan.update(
                harness=harness.harness,
                effective_harness=adapter.name,
                stages=[spec.name for spec in selected],
                mcp_attached=external and adapter.capabilities.supports_mcp and (
                    options["attach_mcp"] or "ai-researcher" in adapter.config.mcp_servers
                ),
                allow_mcp_exec=options["allow_mcp_exec"],
                skills={
                    spec.name: [skill.name for skill in skills if skill.stage == spec.skill_stage]
                    for spec in selected
                },
            )
            if generate_paper:
                plan.update(
                    generate_paper=True,
                    paper_max_repair_attempts=paper_repairs,
                    latex_tools=_tools(LATEX_TOOLS),
                )
    except (CheckpointError, OSError, ValueError, HarnessUnavailableError) as error:
        raise CLIError(_redact(str(error), credentials)) from None
    env["AGENT_HARNESS"] = harness.harness
    idea = _read_input(args.idea, args.idea_file, "idea")
    references = _read_input(args.references, args.references_file, "references")
    task_level = env.get("TASK_LEVEL") or "task1"
    if task_level not in TASK_LEVELS:
        raise CLIError("TASK_LEVEL must be task1 or task2.")
    try:
        execution_mode = resolve_execution_mode(
            "local" if external and not env.get("EXECUTION_MODE", "").strip() else None,
            env=env,
        )
        port = _port(env.get("PORT") or "12345")
        max_iter = int(env.get("MAX_ITER_TIMES") or "0")
    except argparse.ArgumentTypeError as error:
        raise CLIError(f"PORT is invalid. The {error}.") from None
    except ValueError:
        raise CLIError(
            "Use docker, local or auto for EXECUTION_MODE and an integer for MAX_ITER_TIMES."
        ) from None
    if max_iter < 0:
        raise CLIError("MAX_ITER_TIMES must be non-negative.")

    path = (
        PROJECT_ROOT
        / "benchmark"
        / "final"
        / plan["category"]
        / f"{plan['instance_id']}.json"
    )
    try:
        instance = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise CLIError(
            "Could not load the selected benchmark JSON. Choose an instance from benchmark list."
        ) from None
    if not isinstance(instance, dict) or (
        (not external or idea is None) and task_level not in instance
    ):
        raise CLIError(
            "The selected benchmark instance does not contain the requested task level."
        )
    if references is None and not instance.get("source_papers"):
        raise CLIError(
            "Supply --references or --references-file. The benchmark instance has no source papers."
        )

    search = (
        _search_config(env)
        if args.dry_run or args.search_provider is not None
        else None
    )
    if search and search.get("configured_provider") == "invalid":
        raise CLIError(search["message"])
    plan.update(
        mode=mode,
        task_level=task_level,
        benchmark_path=str(path),
        idea_source="unused"
        if mode == REFERENCE_IDEA_MODE and not external
        else _input_source(idea, args.idea_file),
        references_source=_input_source(references, args.references_file),
        execution_mode=execution_mode,
        search_provider=(search or {}).get("configured_provider"),
        workplace_name=env.get("WORKPLACE_NAME") or "workplace",
        container_name=env.get("CONTAINER_NAME") or "paper_eval",
        port=port,
        cache_path=env.get("CACHE_PATH") or "cache",
        max_iter_times=max_iter,
    )
    if args.dry_run:
        print_report(
            _redact(plan, credentials),
            as_json=args.json,
            title="Research execution plan",
        )
        return 0
    return _launch_workflow(idea, references, mode, plan["log_path"], env, credentials)


def _input_source(value: str | None, path: Path | None) -> str:
    if value is None:
        return "benchmark"
    return "file" if path is not None else "text"


def _launch_workflow(
    idea: str | None,
    references: str | None,
    mode: str,
    log_path: str | None,
    env: Mapping[str, str],
    credentials: re.Pattern | None,
    *,
    saved_request: dict | None = None,
) -> int:
    import global_state
    from research_agent.token_budget import format_usage_status

    status = 0
    with temporary_environment(env):
        print_usage = global_state.PRINT_USAGE_SUMMARY.set(False)
        global_state.LAST_USAGE_SUMMARY = None
        try:
            from main_ai_researcher import main_ai_researcher

            options = {"saved_request": saved_request} if saved_request is not None else {}
            output = main_ai_researcher(idea, references, mode, log_path=log_path, **options)
            if mode == PAPER_MODE and isinstance(output, (str, Path)) and str(output):
                print(_redact(f"Paper PDF: {output}", credentials))
            elif isinstance(output, str) and output and mode != PAPER_MODE:
                print(_redact(output, credentials))
        except (ImportError, OSError, RuntimeError, ValueError) as error:
            print(_redact(str(error), credentials), file=sys.stderr)
            status = 1
        finally:
            global_state.PRINT_USAGE_SUMMARY.reset(print_usage)
            if global_state.LAST_USAGE_SUMMARY is not None:
                print(format_usage_status(global_state.LAST_USAGE_SUMMARY))
    return status


def run_paper(args: argparse.Namespace) -> int:
    env, credentials, plan = _workflow_plan(args)
    try:
        from paper_agent.harness_paper import parse_repair_attempts

        harness = HarnessConfig.from_env(env)
        adapter = create_harness(harness.harness, config=harness, env=env)
        external = adapter.name != DEFAULT_HARNESS
        repairs = parse_repair_attempts(env.get("PAPER_MAX_REPAIR_ATTEMPTS"))
    except (ValueError, HarnessUnavailableError) as error:
        raise CLIError(_redact(str(error), credentials)) from None
    env["AGENT_HARNESS"] = harness.harness
    if args.dry_run:
        plan.update(mode=PAPER_MODE, tools=_tools(LATEX_TOOLS))
        if external:
            plan.update(
                harness=harness.harness,
                effective_harness=adapter.name,
                workspace=env.get("PAPER_WORKSPACE", "").strip() or None,
                run_id=env.get("PAPER_RUN_ID", "").strip() or None,
                output_dir=env.get("PAPER_OUTPUT_DIR", "").strip() or None,
                max_repair_attempts=repairs,
            )
        print_report(
            _redact(plan, credentials), as_json=args.json, title="Paper generation plan"
        )
        return 0
    return _launch_workflow("", "", PAPER_MODE, plan["log_path"], env, credentials)


def _checkpoint_directory(args: argparse.Namespace, env: Mapping[str, str]) -> Path:
    value = str(args.checkpoint_dir) if args.checkpoint_dir is not None else env.get("CHECKPOINT_DIR", "")
    if not value.strip():
        raise CLIError("Set --checkpoint-dir or CHECKPOINT_DIR to select a checkpoint directory.")
    return checkpoint_options({"CHECKPOINT_DIR": value})["checkpoint_dir"]


def _next_stage(saved: dict) -> str | None:
    completed = {
        stage["stage"] for stage in saved["stages"]
        if stage["status"] == "completed" and stage["exit_code"] == 0
    }
    return next((stage for stage in saved["request"].get("stages", []) if stage not in completed), None)


def _resume(args: argparse.Namespace) -> int:
    env, credentials = _read_environment()
    try:
        validate_run_id(args.run_id)
        directory = _checkpoint_directory(args, env)
        saved = CheckpointStore(directory, credentials=credentials, create=False).get_run(args.run_id)
        request = saved["request"]
        env.update(
            CATEGORY=saved["category"], INSTANCE_ID=saved["instance_id"],
            AGENT_HARNESS=saved["harness"], TASK_LEVEL=request["task_level"],
            EXECUTION_MODE=request["execution_mode"], CHECKPOINT_DIR=str(directory),
            CHECKPOINT_RUN_ID=args.run_id, RESUME_RUN="true",
        )
        if saved["harness"] == DEFAULT_HARNESS:
            settings = request["builtin_settings"]
            for key in (
                "COMPLETION_MODEL", "CHEEP_MODEL", "LLM_PROVIDER", "SEARCH_PROVIDER",
                "WORKPLACE_NAME", "CONTAINER_NAME", "CACHE_PATH", "PORT", "MAX_ITER_TIMES",
            ):
                env[key] = str(settings[key])
        else:
            env.update(
                HARNESS_MODEL=request["harness_model"] or "",
                LLM_PROVIDER=request["harness_provider"] or "",
            )
        for field, setting in (("max_tokens", "MAX_TOKENS_BUDGET"), ("max_cost_usd", "MAX_COST_USD")):
            if saved["usage"] is not None:
                env.setdefault(setting, str(saved["usage"].get(field) or 0))
        env, credentials, plan = _workflow_plan(args, (env, credentials))
    except (CheckpointError, KeyError, OSError, ValueError) as error:
        raise CLIError(_redact(str(error), credentials)) from None

    mode = RUN_MODES.get(saved["mode"].lower(), saved["mode"])
    if args.dry_run:
        plan.update(
            mode=mode, harness=saved["harness"], task_level=request["task_level"],
            execution_mode=request["execution_mode"], stages=request["stages"],
            workplace=saved["workplace"], next_stage=_next_stage(saved),
            checkpoint_dir=str(directory), run_id=args.run_id, resume=True,
            status=saved["status"], request_count=saved["request_count"],
        )
        print_report(_redact(plan, credentials), as_json=args.json, title="Research resume plan")
        return 0
    return _launch_workflow(request["idea"], request["references"], mode, plan["log_path"],
                            env, credentials, saved_request=request)


def _checkpoints(args: argparse.Namespace) -> int:
    env, credentials = _read_environment()
    command = args.checkpoint_command
    try:
        directory = _checkpoint_directory(args, env)
        if hasattr(args, "run_id"):
            validate_run_id(args.run_id)
        store = CheckpointStore(directory, credentials=credentials, create=False)
        match command:
            case "list":
                report = store.list_runs()
            case "show":
                report = store.get_run(args.run_id)
            case "delete":
                store.delete_run(args.run_id)
                report = {"run_id": args.run_id, "deleted": True}
            case "clean":
                report = store.clean_runs(completed_only=not args.all)
    except CheckpointNotFoundError as error:
        if command not in {"list", "clean"}:
            raise CLIError(_redact(str(error), credentials)) from None
        report = []
    except (CheckpointError, OSError, ValueError) as error:
        raise CLIError(_redact(str(error), credentials)) from None

    report = _redact(report, credentials, keys=True)
    if args.json:
        print(json.dumps(report, indent=2))
    elif command == "list":
        for run in report:
            print(f"{run['run_id']}  {run['status']}  {run['completed_stages']}/{run['total_stages']} stages")
    elif command == "clean":
        for run_id in report:
            print(run_id)
    else:
        print_report(report, as_json=False, title="Research checkpoint")
    return 0


def _add_checkpoint_directory(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--checkpoint-dir", type=Path, help="Checkpoint directory (CHECKPOINT_DIR).")


def _add_checkpoint_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="checkpoint_command", required=True)
    listing = commands.add_parser("list", help="List checkpoint runs.")
    show = commands.add_parser("show", help="Inspect a checkpoint run.")
    delete = commands.add_parser("delete", help="Delete an unlocked checkpoint run.")
    clean = commands.add_parser("clean", help="Delete unlocked completed runs.")
    clean.add_argument("--all", action="store_true", help="Include incomplete runs.")
    for command in (show, delete):
        command.add_argument("run_id")
    for command in (listing, show, delete, clean):
        _add_checkpoint_directory(command)
        command.add_argument("--json", action="store_true", help="Print checkpoints as JSON.")
        command.set_defaults(handler=_checkpoints)


def _ui(args: argparse.Namespace) -> int:
    env, credentials = _read_environment()
    host = args.host or env.get("WEB_HOST") or "127.0.0.1"
    try:
        port = (
            args.port if args.port is not None else _port(env.get("WEB_PORT") or "7039")
        )
    except argparse.ArgumentTypeError as error:
        raise CLIError(f"WEB_PORT is invalid. The {error}.") from None
    installed = _installed("gradio")
    if args.dry_run:
        plan = {"host": host, "port": port, "gradio_installed": installed}
        print_report(
            _redact(plan, credentials), as_json=args.json, title="WebUI launch plan"
        )
        return 0
    if not installed:
        print(
            'Install WebUI dependencies with: pip install "ai-researcher[webui]"',
            file=sys.stderr,
        )
        return 1
    with temporary_environment({"WEB_HOST": host, "WEB_PORT": str(port)}):
        import web_ai_researcher

        web_ai_researcher.main()
    return 0


def _mcp(args: argparse.Namespace) -> int:
    from research_agent.mcp import (
        ScientificMcpServer,
        build_mcp_server_config,
        create_scientific_tools,
        format_mcp_config,
    )

    env, credentials = _read_environment()
    try:
        match args.mcp_command:
            case "serve":
                return ScientificMcpServer(
                    workspace=args.workspace,
                    allow_exec=args.allow_exec,
                    extra_skill_dirs=args.skills_dir,
                    env=env,
                    credentials=credentials,
                ).serve_stdio()
            case "tools":
                registry = create_scientific_tools(
                    workspace=args.workspace, allow_exec=args.allow_exec, env=env
                )
                tools = _redact(registry.list_tools(), credentials)
                if args.json:
                    print(json.dumps(tools, indent=2))
                else:
                    for tool in tools:
                        print(f"{tool['name']}  {tool['description']}")
            case "config":
                config = build_mcp_server_config(
                    workspace=args.workspace,
                    allow_exec=args.allow_exec,
                    server_name=args.server_name,
                )
                config = {
                    _redact(name, credentials): _redact(server, credentials)
                    for name, server in config.items()
                }
                print(format_mcp_config(config, fmt=args.format))
    except (OSError, ValueError, RuntimeError) as error:
        raise CLIError(_redact(str(error), credentials)) from None
    return 0


def _skills(args: argparse.Namespace) -> int:
    from research_agent.skills import STAGES, discover_skills, load_skill_content

    _, credentials = _read_environment()
    try:
        if args.skills_command == "show":
            text = load_skill_content(
                args.name, include_frontmatter=args.raw, extra_dirs=args.skills_dir
            )
            end = "" if args.raw or text.endswith("\n") else "\n"
            print(_redact(text, credentials), end=end)
            return 0
        if args.stage is not None and args.stage not in STAGES:
            raise ValueError(f"Choose a skill stage from {', '.join(STAGES)}.")
        skills = _redact(
            [
                skill.to_dict()
                for skill in discover_skills(args.skills_dir)
                if args.stage is None or args.stage == skill.stage
            ],
            credentials,
        )
    except (OSError, ValueError, RuntimeError) as error:
        raise CLIError(_redact(str(error), credentials)) from None
    if args.json:
        print(json.dumps(skills, indent=2))
    else:
        for skill in skills:
            print(f"{skill['name']}  [{skill['stage']}]  {skill['description']}")
    return 0


def _add_mcp_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="mcp_command", required=True)
    serve = commands.add_parser("serve", help="Serve MCP requests over stdio.")
    serve.add_argument("--skills-dir", type=Path, action="append", default=[])
    tools = commands.add_parser("tools", help="List MCP tools.")
    tools.add_argument("--json", action="store_true")
    config = commands.add_parser("config", help="Print a client configuration.")
    config.add_argument("--server-name", default="ai-researcher")
    config.add_argument("--format", choices=("json", "claude", "codex"), default="json")
    for command in (serve, tools, config):
        command.add_argument(
            "--workspace", type=Path, help="Workspace directory (default: current directory)."
        )
        command.add_argument(
            "--allow-exec", action="store_true", help="Enable trusted host shell commands."
        )
        command.set_defaults(handler=_mcp)


def _add_skills_commands(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="skills_command", required=True)
    listing = commands.add_parser("list", help="List scientific skills.")
    listing.add_argument("--stage", help="Filter by research stage.")
    listing.add_argument("--json", action="store_true")
    show = commands.add_parser("show", help="Print a skill's instructions.")
    show.add_argument("name")
    show.add_argument("--raw", action="store_true", help="Include the frontmatter.")
    for command in (listing, show):
        command.add_argument("--skills-dir", type=Path, action="append", default=[])
        command.set_defaults(handler=_skills)


def cli(argv: Sequence[str] | None = None) -> int:
    parser = command_parser(
        "ai-researcher", "Run and diagnose AI-Researcher workflows."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    doctor = commands.add_parser(
        "doctor", help="Inspect the environment and toolchain."
    )
    doctor.add_argument(
        "--json", action="store_true", help="Print diagnostics as JSON."
    )
    doctor.add_argument(
        "--check-docker", action="store_true", help="Probe the Docker daemon."
    )
    doctor.add_argument(
        "--strict", action="store_true", help="Exit with status 1 if a check fails."
    )
    doctor.set_defaults(handler=_doctor)

    harness = commands.add_parser("harness", help="Inspect research agent harnesses.")
    harness_commands = harness.add_subparsers(dest="harness_command", required=True)
    listing = harness_commands.add_parser("list", help="List adapters and detected binaries.")
    listing.add_argument("--json", action="store_true", help="Print the list as JSON.")
    listing.set_defaults(handler=_list_harnesses)

    _add_mcp_commands(
        commands.add_parser("mcp", help="Serve and configure scientific MCP tools.")
    )
    _add_skills_commands(
        commands.add_parser("skills", help="Browse scientific workflow skills.")
    )

    _add_run_arguments(commands.add_parser("run", help="Run the research workflow."))
    resume = commands.add_parser("resume", help="Resume a checkpointed research run.")
    resume.add_argument("run_id")
    _add_checkpoint_directory(resume)
    _add_budget_and_log_arguments(resume)
    _add_dry_run_options(resume)
    resume.set_defaults(handler=_resume)
    _add_checkpoint_commands(commands.add_parser("checkpoints", help="Inspect and manage research checkpoints."))
    add_paper_arguments(
        commands.add_parser("paper", help="Generate a paper from research output.")
    )

    ui = commands.add_parser("ui", help="Launch the WebUI.")
    ui.add_argument("--host", help="Bind host (WEB_HOST, default: 127.0.0.1).")
    ui.add_argument("--port", type=_port, help="Bind port (WEB_PORT, default: 7039).")
    _add_dry_run_options(ui)
    ui.set_defaults(handler=_ui)
    return dispatch(parser, argv)

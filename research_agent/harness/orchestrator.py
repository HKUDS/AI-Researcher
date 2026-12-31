"""Run scientific workflow stages through a research harness."""

import asyncio
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import perf_counter
from typing import Any

from research_agent.diagnostics import credential_pattern, redact
from research_agent.mcp import build_mcp_server_config
from research_agent.skills import parse_skill_frontmatter, skills_for_stage
from research_agent.token_budget import BudgetExceededError, get_active_tracker
from research_agent.workflow_config import (
    DETAILED_IDEA_MODE,
    REFERENCE_IDEA_MODE,
    validate_selection,
)

from .cli_base import _mcp_credentials
from .protocol import (
    DEFAULT_HARNESS,
    HarnessAdapter,
    HarnessConfig,
    HarnessError,
    HarnessEvent,
    HarnessEventCallback,
    HarnessResult,
    HarnessTask,
    HarnessUsage,
    _Serializable,
)
from .registry import create_harness

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_MCP_SERVER = "ai-researcher"


class _OrchestrationData(_Serializable):
    _credentials: re.Pattern | None = None

    def to_dict(self) -> dict[str, Any]:
        return redact(
            super().to_dict(),
            self._credentials or credential_pattern(os.environ),
            keys=True,
        )


@dataclass(frozen=True)
class StageSpec(_OrchestrationData):
    name: str
    skill_stage: str
    title: str
    description: str
    expected_artifacts: tuple[str, ...] = ()


_SURVEY = StageSpec(
    "survey",
    "survey",
    "Literature survey",
    "Compare the supplied references and relevant work. Record evidence and open questions.",
)
_IDEA = StageSpec(
    "idea",
    "idea",
    "Research ideation",
    "Propose a testable idea grounded in the survey and explain why it is worth pursuing.",
)
_PLAN = StageSpec(
    "plan",
    "plan",
    "Experiment design",
    "Specify the method, datasets, baselines, metrics, and conditions for a fair comparison.",
)
_IMPLEMENT = StageSpec(
    "implement",
    "implement",
    "Implementation and experiments",
    "Implement the proposed method in the workspace and run feasible checks or experiments. "
    "Record commands, configurations, measured results, and limitations.",
    ("experiment_results.md",),
)
_ANALYZE = StageSpec(
    "analyze",
    "paper",
    "Analysis and reporting",
    "Interpret the available results and draft an evidence-backed research report. "
    "Identify missing measurements and distinguish them from observed results.",
    ("research_report.md",),
)


def parse_stage_selection(value: str | Sequence[str] | None) -> tuple[str, ...] | None:
    """Parse stage names, preserving empty entries for validation."""
    if not value or (isinstance(value, str) and not value.strip()):
        return None
    values = value.split(",") if isinstance(value, str) else value
    return tuple(stage.strip().lower() for stage in values)


def pipeline_stages(
    mode: str, selected: Sequence[str] | None = None
) -> tuple[StageSpec, ...]:
    """Return the selected stages in their mode's pipeline order."""
    mode_key = mode.strip().lower()
    if mode_key in ("plan", DETAILED_IDEA_MODE.lower()):
        pipeline = (_SURVEY, _PLAN, _IMPLEMENT, _ANALYZE)
    elif mode_key in ("idea", REFERENCE_IDEA_MODE.lower()):
        pipeline = (_SURVEY, _IDEA, _PLAN, _IMPLEMENT, _ANALYZE)
    else:
        raise ValueError(f"Unsupported research mode {mode!r}. Choose plan or idea.")
    if selected is None:
        return pipeline
    names = tuple(spec.name for spec in pipeline)
    requested = set(parse_stage_selection(selected) or ())
    if not requested or requested.difference(names):
        raise ValueError(f"Invalid stage selection. Choose from {', '.join(names)}.")
    return tuple(spec for spec in pipeline if spec.name in requested)


@dataclass
class OrchestrationRequest(_OrchestrationData):
    mode: str
    category: str
    instance_id: str
    instance_path: Path
    workplace_root: Path
    task_level: str = "task1"
    idea: str | None = None
    references: str | None = None
    harness: str = DEFAULT_HARNESS
    execution_mode: str = "local"
    attach_mcp: bool = True
    allow_mcp_exec: bool = False
    extra_skill_dirs: tuple[Path, ...] = ()
    stages: tuple[str, ...] | None = None
    reuse_session: bool = True
    log_path: Path | None = None


@dataclass
class StageOutcome(_OrchestrationData):
    stage: str
    status: str
    exit_code: int
    output_text: str
    output_file: str
    session_id: str | None = None
    duration_seconds: float = 0.0
    usage: HarnessUsage | None = None
    artifacts: list[str] = field(default_factory=list)
    skills_used: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "completed" and self.exit_code == 0


@dataclass
class OrchestrationResult(_OrchestrationData):
    harness: str
    mode: str
    category: str
    instance_id: str
    workplace: str
    status: str
    stages: list[StageOutcome]
    final_output: str
    duration_seconds: float
    mcp_attached: bool
    allow_mcp_exec: bool
    summary_path: str | None = None
    manifest_path: str | None = None
    usage_snapshot: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "completed"


def _benchmark_inputs(request: OrchestrationRequest) -> tuple[str, str]:
    try:
        instance = json.loads(
            request.instance_path.expanduser().read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        raise ValueError("Could not load the selected benchmark JSON.") from None
    if not isinstance(instance, dict):
        raise ValueError("The benchmark instance must be a JSON object.")

    def resolve_input(value: str | None, field: str) -> str:
        if value is not None:
            return value
        if instance.get(field) is None:
            raise ValueError(f"The selected benchmark instance is missing {field!r}.")
        value = instance[field]
        return (
            value
            if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False, indent=2)
        )

    return (
        resolve_input(request.idea, request.task_level),
        resolve_input(request.references, "source_papers"),
    )


def _skill_file(path: Path) -> Path:
    path = path.expanduser().resolve()
    return path / "SKILL.md" if path.is_dir() else path


def _skill_names(paths: tuple[Path, ...]) -> list[str]:
    names = {}
    for path in paths:
        if path.suffix.lower() not in {".md", ".markdown"}:
            continue
        try:
            metadata, _ = parse_skill_frontmatter(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        fallback = path.parent.name if path.name == "SKILL.md" else path.stem
        name = metadata.get("name")
        names[name if isinstance(name, str) and name else fallback] = None
    return list(names)


def _stage_task(
    spec: StageSpec,
    request: OrchestrationRequest,
    workplace: Path,
    idea: str,
    references: str,
    result: OrchestrationResult,
    session_id: str | None,
) -> HarnessTask:
    previous = "\n".join(
        f"- {stage.stage}: {Path(stage.output_file).relative_to(workplace).as_posix()}"
        for stage in result.stages
    )
    sections = [
        f"# {spec.title}\n{spec.description}",
        f"Research mode: {request.mode}\nBenchmark: {request.category}/{request.instance_id}\n"
        f"Task level: {request.task_level}\nWorkspace: {workplace}\n"
        f"Execution mode setting: {request.execution_mode}",
        f"## Research idea or benchmark task\n{idea}",
        f"## References\n{references}",
    ]
    if previous:
        sections.append(
            f"## Previous stage outputs\nRead the relevant notes before proceeding.\n{previous}"
        )
    if spec.expected_artifacts:
        sections.append(
            f"Write these workspace artifacts when applicable: {', '.join(spec.expected_artifacts)}."
        )
    if result.mcp_attached:
        sections.append(
            "The ai-researcher MCP server provides scientific search, benchmark and skill "
            "inspection, workspace file reads, and runtime diagnostics. Check the available "
            "tools before using optional command execution."
        )
    sections.append(
        "Return a concise Markdown record of this stage, including any artifacts and limitations."
    )
    return HarnessTask(
        prompt="\n\n".join(sections),
        stage=spec.name,
        working_dir=workplace,
        expected_artifacts=spec.expected_artifacts,
        resume_session_id=session_id,
    )


class ResearchHarnessOrchestrator:
    """Run one research workflow with its own workspace and stage configurations."""

    def __init__(
        self,
        adapter: HarnessAdapter | None = None,
        env: Mapping[str, str] | None = None,
        on_event: HarnessEventCallback | None = None,
    ) -> None:
        self.adapter = adapter
        self.env = env
        self.on_event = on_event

    def run(self, request: OrchestrationRequest) -> OrchestrationResult:
        started = perf_counter()
        validate_selection(request.category, request.instance_id)
        specs = pipeline_stages(request.mode, request.stages)
        idea, references = _benchmark_inputs(request)
        workplace = request.workplace_root.expanduser().resolve()
        (workplace / "stages").mkdir(parents=True, exist_ok=True)
        source = (
            PROJECT_ROOT
            / "benchmark"
            / "process"
            / "dataset_candidate"
            / request.category
        )
        dataset = workplace / "dataset_candidate"
        if source.is_dir() and not dataset.exists():
            shutil.copytree(source, dataset)

        env = os.environ if self.env is None else self.env
        if self.adapter is None:
            config = HarnessConfig.from_env({**env, "AGENT_HARNESS": request.harness})
            adapter = create_harness(
                request.harness, config=replace(config, workplace=workplace), env=env
            )
        else:
            adapter = copy(self.adapter)
        config = adapter.config
        child_env = {**(self.env or {}), **config.env_overrides}
        servers = deepcopy(config.mcp_servers)
        if (
            request.attach_mcp
            and adapter.capabilities.supports_mcp
            and _MCP_SERVER not in servers
        ):
            scientific = build_mcp_server_config(
                workspace=workplace, allow_exec=request.allow_mcp_exec
            )
            server = scientific[_MCP_SERVER]
            for directory in request.extra_skill_dirs:
                server["args"].extend(
                    ("--skills-dir", str(directory.expanduser().resolve()))
                )
            # The server runs from the workspace, which can be outside a source checkout.
            python_path = child_env.get("PYTHONPATH", env.get("PYTHONPATH", ""))
            server["env"] = {
                "PYTHONPATH": os.pathsep.join(
                    filter(None, (str(PROJECT_ROOT), python_path))
                )
            }
            servers.update(scientific)
        mcp_attached = adapter.capabilities.supports_mcp and _MCP_SERVER in servers
        credentials = credential_pattern(
            os.environ, child_env, *_mcp_credentials(servers)
        )
        tracker = get_active_tracker()
        result = OrchestrationResult(
            harness=adapter.name,
            mode=request.mode,
            category=request.category,
            instance_id=request.instance_id,
            workplace=str(workplace),
            status="completed",
            stages=[],
            final_output="",
            duration_seconds=0.0,
            mcp_attached=mcp_attached,
            allow_mcp_exec=request.allow_mcp_exec,
            manifest_path=str(workplace / "run_manifest.json"),
        )
        result._credentials = credentials
        log_path = (
            request.log_path.expanduser().absolute()
            if request.log_path is not None
            else None
        )

        def log(message: str) -> None:
            if log_path is not None:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("a", encoding="utf-8") as stream:
                    stream.write(
                        redact(f"[{result.harness}] {message}", credentials) + "\n"
                    )

        def publish(event: HarnessEvent) -> None:
            if self.on_event is not None:
                self.on_event(
                    replace(
                        event,
                        harness=redact(event.harness, credentials),
                        content=redact(event.content, credentials),
                        data=redact(event.data, credentials, keys=True),
                    )
                )

        def finish(status: str) -> OrchestrationResult:
            result.status = status
            result.duration_seconds = perf_counter() - started
            if tracker is not None:
                result.usage_snapshot = redact(
                    tracker.snapshot(), credentials, keys=True
                )
            manifest = workplace / "run_manifest.json"
            manifest.write_text(
                json.dumps(
                    result.to_dict(), indent=2, ensure_ascii=False, allow_nan=False
                )
                + "\n",
                encoding="utf-8",
            )
            return result

        resume_id = None
        for spec in specs:
            skills = skills_for_stage(
                spec.skill_stage, extra_dirs=request.extra_skill_dirs
            )
            skill_paths = tuple(
                dict.fromkeys(map(_skill_file, (*config.skill_paths, *skills)))
            )
            skill_names = _skill_names(skill_paths)
            adapter.config = replace(
                config,
                workplace=workplace,
                skill_paths=skill_paths,
                mcp_servers=deepcopy(servers),
                env_overrides=child_env.copy(),
            )
            task = _stage_task(
                spec, request, workplace, idea, references, result, resume_id
            )
            log(f"{spec.name} started.")
            try:
                stage_result = adapter.run_task(
                    task, on_event=publish if self.on_event is not None else None
                )
            except BudgetExceededError as error:
                result.metadata.update(failed_stage=spec.name, error=str(error))
                if tracker is None:
                    result.usage_snapshot = redact(
                        error.snapshot, credentials, keys=True
                    )
                log(f"{spec.name}: {error}")
                finish("budget_exceeded")
                raise
            except HarnessError as error:
                stage_result = HarnessResult(
                    adapter.name,
                    "failed",
                    getattr(error, "partial_output", ""),
                    exit_code=getattr(error, "exit_code", None) or 1,
                    metadata={"error": str(error)},
                )

            output = redact(stage_result.output_text, credentials)
            output_file = workplace / "stages" / f"{spec.name}.md"
            output_file.write_text(output, encoding="utf-8")
            outcome = StageOutcome(
                stage=spec.name,
                status=stage_result.status,
                exit_code=stage_result.exit_code,
                output_text=output,
                output_file=str(output_file),
                session_id=redact(stage_result.session_id, credentials),
                duration_seconds=stage_result.duration_seconds,
                usage=(
                    replace(
                        stage_result.usage,
                        model=redact(stage_result.usage.model, credentials),
                    )
                    if stage_result.usage is not None
                    else None
                ),
                artifacts=redact(list(stage_result.artifacts), credentials),
                skills_used=redact(skill_names, credentials),
                metadata=redact(stage_result.metadata, credentials, keys=True),
            )
            outcome._credentials = credentials
            result.stages.append(outcome)
            result.final_output = output
            if not outcome.ok:
                detail = (
                    outcome.metadata.get("error")
                    or output.strip()
                    or f"exit code {outcome.exit_code}"
                )
                result.metadata.update(failed_stage=spec.name, error=detail)
                log(f"{spec.name} failed: {detail}")
                return finish("failed")
            log(f"{spec.name} completed. Output: stages/{spec.name}.md")
            if request.reuse_session and adapter.capabilities.supports_resume:
                resume_id = stage_result.session_id

        summary_path = workplace / "research_summary.md"
        links = "\n".join(
            f"- [{stage.stage}](stages/{stage.stage}.md)" for stage in result.stages
        )
        summary_path.write_text(
            redact(
                f"# Research summary\n\n{request.category}/{request.instance_id}\n\n"
                f"## Stages\n\n{links}\n\n## Final output\n\n{result.final_output}\n",
                credentials,
            ),
            encoding="utf-8",
        )
        result.summary_path = str(summary_path)
        log(f"Research workflow completed. Summary: {summary_path}")
        return finish("completed")

    async def arun(self, request: OrchestrationRequest) -> OrchestrationResult:
        return await asyncio.to_thread(self.run, request)


def run_harness_workflow(
    request: OrchestrationRequest,
    *,
    env: Mapping[str, str] | None = None,
    on_event: HarnessEventCallback | None = None,
) -> OrchestrationResult:
    """Run a scientific workflow with the selected harness."""
    return ResearchHarnessOrchestrator(env=env, on_event=on_event).run(request)

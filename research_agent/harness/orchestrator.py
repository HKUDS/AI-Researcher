"""Run scientific workflow stages through a research harness."""

import asyncio
import json
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from copy import copy, deepcopy
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from time import perf_counter
from typing import Any

from research_agent.checkpoints import (
    CheckpointStore,
    RequestCheckpointJournal,
    atomic_write_text,
    compute_run_fingerprint,
    new_run_id,
    use_request_journal,
)
from research_agent.diagnostics import credential_pattern, redact
from research_agent.mcp import build_mcp_server_config
from research_agent.skills import parse_skill_frontmatter, skills_for_stage
from research_agent.token_budget import (
    BudgetExceededError,
    TokenBudgetTracker,
    get_active_tracker,
    use_tracker,
)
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
_IGNORED_WORKSPACE_DIRS = frozenset({"stages", "dataset_candidate", "__pycache__", ".git"})
_IGNORED_WORKSPACE_FILES = frozenset({"run_manifest.json", "research_summary.md"})


def _read_regular_file(path: Path, workplace: Path) -> bytes | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if not path.resolve().is_relative_to(workplace):
            return None
        return path.read_bytes()
    except (OSError, RuntimeError):
        return None


def _workspace_file_states(workplace: Path) -> dict[str, tuple[int, int]]:
    states: dict[str, tuple[int, int]] = {}
    if not workplace.is_dir():
        return states
    for root, dirs, files in os.walk(workplace):
        root_path = Path(root)
        rel_root = root_path.relative_to(workplace)
        dirs[:] = sorted(
            name
            for name in dirs
            if not name.startswith(".")
            and (rel_root != Path(".") or name not in _IGNORED_WORKSPACE_DIRS)
            and name != "__pycache__"
            and not (root_path / name).is_symlink()
        )
        for name in sorted(files):
            if name.startswith(".") or name.endswith(".pyc"):
                continue
            if rel_root == Path(".") and name in _IGNORED_WORKSPACE_FILES:
                continue
            candidate = root_path / name
            try:
                if candidate.is_symlink() or not candidate.is_file():
                    continue
                resolved = candidate.resolve()
                if not resolved.is_relative_to(workplace):
                    continue
                stat_result = candidate.stat()
            except (OSError, RuntimeError):
                continue
            rel = candidate.relative_to(workplace).as_posix()
            states[rel] = (stat_result.st_mtime_ns, stat_result.st_size)
    return states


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
    checkpoint_dir: Path | None = None
    run_id: str | None = None
    resume: bool = False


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


@dataclass(frozen=True)
class _RunCheckpoint:
    store: CheckpointStore
    run_id: str
    token: str
    saved: dict[str, Any] | None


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
        env = os.environ if self.env is None else self.env
        if request.checkpoint_dir is None:
            self._prepare_workplace(workplace, request.category)
            adapter = self._select_adapter(request.harness, workplace, env)
            return self._run_pipeline(
                request, specs, idea, references, adapter, started
            )

        if request.resume and request.run_id is None:
            raise ValueError("Resuming requires a checkpoint run ID.")
        run_id = request.run_id or new_run_id(request.category, request.instance_id)
        adapter = self._select_adapter(request.harness, workplace, env)
        config = adapter.config
        credentials = credential_pattern(
            os.environ,
            env,
            config.env_overrides,
            *_mcp_credentials(config.mcp_servers),
        )
        stored_request = asdict(request)
        for key in ("checkpoint_dir", "run_id", "resume", "log_path", "workplace_root"):
            stored_request.pop(key)
        stored_request.update(
            harness=adapter.name,
            stages=[spec.name for spec in specs],
            instance_path=request.instance_path.expanduser().absolute(),
            extra_skill_dirs=[
                path.expanduser().absolute() for path in request.extra_skill_dirs
            ],
            harness_model=config.model,
            harness_provider=config.provider,
        )
        fingerprint = compute_run_fingerprint(
            {
                **stored_request,
                "idea": idea,
                "references": references,
            }
        )
        store = CheckpointStore(
            request.checkpoint_dir, credentials=credentials, create=not request.resume
        )
        with store.run_lease(
            run_id,
            fingerprint,
            request=stored_request,
            workplace=workplace,
            resume=request.resume,
        ) as token:
            saved = store.get_run(run_id) if request.resume else None
            if saved is not None:
                workplace = Path(saved["workplace"])
                request = replace(request, workplace_root=workplace)
            self._prepare_workplace(workplace, request.category)
            tracker = get_active_tracker()
            tracking = (
                nullcontext(tracker)
                if tracker is not None
                else use_tracker(TokenBudgetTracker.from_env(env))
            )
            with tracking as tracker:
                if saved is not None and saved["usage"] is not None:
                    tracker.seed_from_snapshot(saved["usage"])
                if saved is None or saved["status"] != "completed":
                    store.save_progress(
                        run_id, token, status="running", usage=tracker.snapshot()
                    )
                checkpoint = _RunCheckpoint(store, run_id, token, saved)
                return self._run_pipeline(
                    request, specs, idea, references, adapter, started, checkpoint
                )

    def _select_adapter(
        self,
        harness: str,
        workplace: Path,
        env: Mapping[str, str],
    ) -> HarnessAdapter:
        if self.adapter is not None:
            return copy(self.adapter)
        config = HarnessConfig.from_env({**env, "AGENT_HARNESS": harness})
        return create_harness(
            harness, config=replace(config, workplace=workplace), env=env
        )

    @staticmethod
    def _prepare_workplace(workplace: Path, category: str) -> None:
        (workplace / "stages").mkdir(parents=True, exist_ok=True)
        source = PROJECT_ROOT / "benchmark" / "process" / "dataset_candidate" / category
        dataset = workplace / "dataset_candidate"
        if source.is_dir() and not dataset.exists():
            shutil.copytree(source, dataset)

    def _run_pipeline(
        self,
        request: OrchestrationRequest,
        specs: tuple[StageSpec, ...],
        idea: str,
        references: str,
        adapter: HarnessAdapter,
        started: float,
        checkpoint: _RunCheckpoint | None = None,
    ) -> OrchestrationResult:
        workplace = request.workplace_root.expanduser().resolve()
        env = os.environ if self.env is None else self.env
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
        previous = {}
        if checkpoint is not None:
            result.metadata.update(
                run_id=checkpoint.run_id,
                checkpoint_dir=str(checkpoint.store.directory),
                resumed_stages=[],
            )
            if checkpoint.saved is not None:
                previous = {
                    stage["stage"]: stage
                    for stage in checkpoint.saved["stages"]
                    if stage["status"] == "completed" and stage["exit_code"] == 0
                }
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

        def finish(
            status: str,
            outcome: StageOutcome | None = None,
            stage_order: int = 0,
        ) -> OrchestrationResult:
            result.status = status
            result.duration_seconds = perf_counter() - started
            if tracker is not None:
                result.usage_snapshot = redact(
                    tracker.snapshot(), credentials, keys=True
                )
            manifest = workplace / "run_manifest.json"
            content = (
                json.dumps(
                    result.to_dict(),
                    indent=2,
                    ensure_ascii=False,
                    allow_nan=False,
                )
                + "\n"
            )
            if checkpoint is None:
                manifest.write_text(content, encoding="utf-8")
            else:
                checkpoint.store.save_progress(
                    checkpoint.run_id,
                    checkpoint.token,
                    status=status,
                    usage=result.usage_snapshot,
                    metadata=result.metadata,
                    stage=outcome.to_dict() if outcome is not None else None,
                    stage_order=stage_order,
                )
                if outcome is not None:
                    atomic_write_text(Path(outcome.output_file), outcome.output_text)
                atomic_write_text(manifest, content)
            return result

        def make_outcome(
            spec: StageSpec,
            stage_result: HarnessResult,
            skill_names: list[str],
            *,
            prior_stage_file: bytes | None = None,
            workspace_files: list[str] | None = None,
        ) -> StageOutcome:
            output_file = workplace / "stages" / f"{spec.name}.md"
            raw_output = stage_result.output_text
            current_stage_file = (
                _read_regular_file(output_file, workplace) if stage_result.ok else None
            )
            if (
                current_stage_file is not None
                and current_stage_file != prior_stage_file
            ):
                authored = current_stage_file.decode("utf-8", errors="replace")
                if authored.strip():
                    raw_output = authored
            output = redact(raw_output, credentials)
            if checkpoint is None:
                output_file.write_text(output, encoding="utf-8")
            metadata = redact(stage_result.metadata, credentials, keys=True)
            if workspace_files:
                metadata = {
                    **metadata,
                    "workspace_files": redact(workspace_files, credentials),
                }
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
                metadata=metadata,
            )
            outcome._credentials = credentials
            result.stages.append(outcome)
            result.final_output = output
            return outcome

        resume_id = None
        reuse_session = request.reuse_session and adapter.capabilities.supports_resume
        for stage_order, spec in enumerate(specs):
            if (saved := previous.get(spec.name)) is not None:
                output_file = workplace / "stages" / f"{spec.name}.md"
                output = saved["output_text"]
                if (
                    not output_file.exists()
                    or output_file.read_bytes() != output.encode("utf-8")
                ):
                    atomic_write_text(output_file, output)
                outcome = StageOutcome(
                    stage=spec.name,
                    status="completed",
                    exit_code=0,
                    output_text=output,
                    output_file=str(output_file),
                    session_id=saved["session_id"],
                    duration_seconds=saved["duration_seconds"],
                    usage=HarnessUsage(**saved["usage"]) if saved["usage"] else None,
                    artifacts=saved["artifacts"],
                    skills_used=saved["skills"],
                    metadata=saved["metadata"],
                )
                outcome._credentials = credentials
                result.stages.append(outcome)
                result.final_output = output
                result.metadata["resumed_stages"].append(spec.name)
                if reuse_session:
                    resume_id = outcome.session_id
                continue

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
            stage_file = workplace / "stages" / f"{spec.name}.md"
            prior_stage_file = _read_regular_file(stage_file, workplace)
            before_files = _workspace_file_states(workplace)
            log(f"{spec.name} started.")
            journal = (
                RequestCheckpointJournal(
                    checkpoint.store,
                    checkpoint.run_id,
                    checkpoint.token,
                    stage=spec.name,
                )
                if checkpoint is not None
                else None
            )
            try:
                with (
                    use_request_journal(journal)
                    if journal is not None
                    else nullcontext()
                ):
                    stage_result = adapter.run_task(
                        task,
                        on_event=publish if self.on_event is not None else None,
                    )
                if journal is not None and stage_result.ok:
                    journal.ensure_replayed()
            except BudgetExceededError as error:
                result.metadata.update(failed_stage=spec.name, error=str(error))
                if tracker is None:
                    result.usage_snapshot = redact(
                        error.snapshot, credentials, keys=True
                    )
                outcome = None
                if checkpoint is not None:
                    outcome = make_outcome(
                        spec,
                        HarnessResult(
                            adapter.name,
                            "budget_exceeded",
                            "",
                            exit_code=1,
                            metadata={"error": str(error)},
                        ),
                        skill_names,
                    )
                finish("budget_exceeded", outcome, stage_order)
                log(f"{spec.name}: {error}")
                raise
            except HarnessError as error:
                stage_result = HarnessResult(
                    adapter.name,
                    "failed",
                    getattr(error, "partial_output", ""),
                    exit_code=getattr(error, "exit_code", None) or 1,
                    metadata={"error": str(error)},
                )
            except BaseException as error:
                if checkpoint is not None:
                    result.metadata.update(failed_stage=spec.name, error=str(error))
                    outcome = make_outcome(
                        spec,
                        HarnessResult(
                            adapter.name,
                            "failed",
                            "",
                            exit_code=1,
                            metadata={"error": str(error)},
                        ),
                        skill_names,
                    )
                    finish("failed", outcome, stage_order)
                raise

            after_files = _workspace_file_states(workplace)
            changed_files = sorted(
                rel
                for rel, state in after_files.items()
                if before_files.get(rel) != state
            )
            outcome = make_outcome(
                spec,
                stage_result,
                skill_names,
                prior_stage_file=prior_stage_file,
                workspace_files=changed_files,
            )
            if not outcome.ok:
                detail = (
                    outcome.metadata.get("error")
                    or outcome.output_text.strip()
                    or f"exit code {outcome.exit_code}"
                )
                result.metadata.update(failed_stage=spec.name, error=detail)
                log(f"{spec.name} failed: {detail}")
                return finish("failed", outcome, stage_order)
            if checkpoint is not None:
                finish("running", outcome, stage_order)
            log(f"{spec.name} completed. Output: stages/{spec.name}.md")
            if reuse_session:
                resume_id = stage_result.session_id

        summary_path = workplace / "research_summary.md"
        links = "\n".join(
            f"- [{stage.stage}](stages/{stage.stage}.md)" for stage in result.stages
        )
        summary = redact(
            f"# Research summary\n\n{request.category}/{request.instance_id}\n\n"
            f"## Stages\n\n{links}\n\n## Final output\n\n{result.final_output}\n",
            credentials,
        )
        if checkpoint is None:
            summary_path.write_text(summary, encoding="utf-8")
        else:
            atomic_write_text(summary_path, summary)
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

"""Generate and compile LaTeX papers from research workspaces via a harness."""

import json
import os
import re
import shutil
from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import perf_counter
from typing import Any

from paper_agent.tex_writer import LatexCompileResult, compile_latex_detailed
from paper_agent.writing_fix import clean_tex_files_in_folder
from research_agent.checkpoints import (
    CheckpointStore,
    atomic_write_text,
    validate_run_id,
)
from research_agent.diagnostics import credential_pattern, redact
from research_agent.harness.cli_base import _mcp_credentials
from research_agent.harness.protocol import (
    DEFAULT_HARNESS,
    HarnessAdapter,
    HarnessConfig,
    HarnessError,
    HarnessEvent,
    HarnessEventCallback,
    HarnessTask,
    _Serializable,
)
from research_agent.harness.registry import create_harness
from research_agent.mcp import build_mcp_server_config
from research_agent.skills import skills_for_stage
from research_agent.token_budget import BudgetExceededError, get_active_tracker
from research_agent.workflow_config import DEFAULT_CATEGORY, DEFAULT_INSTANCE_ID

PROJECT_ROOT = Path(__file__).resolve().parents[1]
_MCP_SERVER = "ai-researcher"
_FIGURE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".pdf"})
_EVIDENCE_PRIORITY = (
    "research_report.md",
    "experiment_results.md",
    "research_summary.md",
    "literature_survey.md",
    "results.json",
    "stages/analyze.md",
    "stages/implement.md",
    "stages/plan.md",
    "stages/survey.md",
    "stages/idea.md",
)
_MAX_INLINE_EVIDENCE_CHARS = 24_000
_MAX_SINGLE_FILE_CHARS = 6_000
_DEFAULT_MAX_REPAIR_ATTEMPTS = 2
_MAX_ALLOWED_REPAIR_ATTEMPTS = 5


class _PaperData(_Serializable):
    _credentials: re.Pattern | None = None

    def to_dict(self) -> dict[str, Any]:
        return redact(
            super().to_dict(),
            self._credentials or credential_pattern(os.environ),
            keys=True,
        )


@dataclass
class PaperGenerationRequest(_PaperData):
    workspace: Path
    output_dir: Path
    harness: str = DEFAULT_HARNESS
    category: str = DEFAULT_CATEGORY
    instance_id: str = DEFAULT_INSTANCE_ID
    main_tex: str = "paper.tex"
    title: str | None = None
    max_repair_attempts: int = _DEFAULT_MAX_REPAIR_ATTEMPTS
    attach_mcp: bool = True
    allow_mcp_exec: bool = False
    extra_skill_dirs: tuple[Path, ...] = ()
    log_path: Path | None = None
    publish_pdf_path: Path | None = None


@dataclass
class PaperGenerationResult(_PaperData):
    harness: str
    status: str
    workspace: str
    output_dir: str
    tex_path: str
    bib_path: str | None
    pdf_path: str | None
    repair_attempts: int
    duration_seconds: float
    session_id: str | None = None
    compile_step: str = ""
    compile_log: str = ""
    manifest_path: str | None = None
    usage_snapshot: dict[str, Any] | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "completed" and self.pdf_path is not None


def parse_repair_attempts(value: str | int | None) -> int:
    if value is None or (isinstance(value, str) and not value.strip()):
        return _DEFAULT_MAX_REPAIR_ATTEMPTS
    try:
        parsed = int(value)
    except ValueError:
        raise ValueError("PAPER_MAX_REPAIR_ATTEMPTS must be an integer.") from None
    if not 0 <= parsed <= _MAX_ALLOWED_REPAIR_ATTEMPTS:
        raise ValueError(
            f"PAPER_MAX_REPAIR_ATTEMPTS must be between 0 and {_MAX_ALLOWED_REPAIR_ATTEMPTS}."
        )
    return parsed


def _is_env_name(name: str) -> bool:
    lower = name.lower()
    return lower == ".env" or lower.startswith(".env.")


def _safe_workspace_files(workspace: Path, output_dir: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, names in os.walk(workspace):
        root_path = Path(root)
        rel_root = root_path.relative_to(workspace)
        filtered_dirs = []
        for name in sorted(dirs):
            if name.startswith(".") or name in {"__pycache__", "dataset_candidate"}:
                continue
            candidate_dir = root_path / name
            if candidate_dir.is_symlink():
                continue
            try:
                resolved = candidate_dir.resolve()
            except OSError:
                continue
            if resolved.is_relative_to(output_dir):
                continue
            if not resolved.is_relative_to(workspace):
                continue
            filtered_dirs.append(name)
        dirs[:] = filtered_dirs

        for name in sorted(names):
            if _is_env_name(name) or name.startswith(".") or name.endswith(".pyc"):
                continue
            candidate = root_path / name
            if candidate.is_symlink() or not candidate.is_file():
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(workspace):
                continue
            if resolved.is_relative_to(output_dir):
                continue
            if rel_root == Path(".") and name == "paper_manifest.json":
                continue
            files.append(candidate)
    return files


def _copy_workspace_figures(
    workspace: Path, files: list[Path], output_dir: Path
) -> list[str]:
    copied: list[str] = []
    figures_dir = output_dir / "figures"
    used_names: set[str] = set()
    for path in files:
        if path.suffix.lower() not in _FIGURE_SUFFIXES:
            continue
        figures_dir.mkdir(parents=True, exist_ok=True)
        rel = path.relative_to(workspace).as_posix()
        target_name = path.name
        if target_name in used_names:
            target_name = rel.replace("/", "_")
        used_names.add(target_name)
        shutil.copyfile(path, figures_dir / target_name)
        copied.append(f"figures/{target_name} (from {rel})")
    return copied


def _collect_inline_evidence(
    workspace: Path, credentials: re.Pattern | None
) -> str:
    sections: list[str] = []
    total = 0
    for rel in _EVIDENCE_PRIORITY:
        path = workspace / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if not path.resolve().is_relative_to(workspace):
                continue
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        text = redact(text, credentials)
        if len(text) > _MAX_SINGLE_FILE_CHARS:
            text = text[:_MAX_SINGLE_FILE_CHARS].rstrip() + "\n[truncated]"
        block = f"### {rel}\n{text}"
        if total + len(block) > _MAX_INLINE_EVIDENCE_CHARS:
            remaining = _MAX_INLINE_EVIDENCE_CHARS - total
            if remaining > 200:
                sections.append(block[:remaining].rstrip() + "\n[truncated]")
            break
        sections.append(block)
        total += len(block)
    return "\n\n".join(sections)


def _skill_file(path: Path) -> Path:
    path = path.expanduser().resolve()
    return path / "SKILL.md" if path.is_dir() else path


def _clean_generated_sources(output_dir: Path, bib_path: Path) -> None:
    clean_tex_files_in_folder(output_dir)
    if bib_path.is_file() and not bib_path.is_symlink():
        lines = bib_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        changed = False
        while lines and "```" in lines[0]:
            lines.pop(0)
            changed = True
        while lines and "```" in lines[-1]:
            lines.pop()
            changed = True
        if changed:
            bib_path.write_text("".join(lines), encoding="utf-8")


def find_latest_harness_workspace(
    root: Path, category: str, instance_id: str
) -> Path | None:
    """Locate the most recent harness run workspace for a category and instance."""
    base = (root / "harness" / category / instance_id).resolve()
    if not base.is_dir():
        return None
    candidates: list[tuple[int, int, Path]] = []
    for manifest in base.rglob("run_manifest.json"):
        if manifest.is_symlink() or not manifest.is_file():
            continue
        try:
            resolved = manifest.resolve()
            if not resolved.is_relative_to(base):
                continue
            data = json.loads(resolved.read_text(encoding="utf-8"))
            mtime = resolved.stat().st_mtime_ns
        except (OSError, ValueError):
            continue
        completed = 1 if isinstance(data, dict) and data.get("status") == "completed" else 0
        candidates.append((completed, mtime, resolved.parent))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def resolve_paper_workspace(
    *,
    workspace: Path | None = None,
    run_id: str | None = None,
    checkpoint_dir: Path | None = None,
    category: str = DEFAULT_CATEGORY,
    instance_id: str = DEFAULT_INSTANCE_ID,
    local_root: Path | None = None,
    project_root: Path = PROJECT_ROOT,
) -> Path:
    """Resolve the source research workspace from explicit path, checkpoint run ID, or latest run."""
    if workspace is not None:
        resolved = workspace.expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(f"Paper workspace directory does not exist: {resolved}")
        return resolved

    if run_id:
        validate_run_id(run_id)
        if checkpoint_dir is None:
            raise ValueError(
                "Set --checkpoint-dir or CHECKPOINT_DIR when resolving a paper workspace with --run-id."
            )
        saved = CheckpointStore(checkpoint_dir, create=False).get_run(run_id)
        resolved = Path(saved["workplace"]).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(
                f"Workspace recorded for checkpoint run '{run_id}' does not exist: {resolved}"
            )
        return resolved

    search_roots = []
    if local_root is not None:
        search_roots.append(local_root.expanduser().resolve())
    search_roots.append((project_root / "research_agent" / "workplace_paper").resolve())
    for root in dict.fromkeys(search_roots):
        if found := find_latest_harness_workspace(root, category, instance_id):
            return found
    raise ValueError(
        "No harness research workspace was found. Run 'ai-researcher run --harness <name>' "
        "first or pass --workspace / --run-id."
    )


def _recover_misplaced_tex_files(
    output_dir: Path, workspace: Path, main_tex: str
) -> None:
    """Recover main_tex (and sibling .bib) if a harness wrote into a nested or root path."""
    target_tex = output_dir / main_tex
    if target_tex.is_file():
        return
    stem = Path(main_tex).stem
    candidates = [
        output_dir / output_dir.name / main_tex,
        workspace / main_tex,
    ]
    for candidate in candidates:
        if candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if not (resolved.is_relative_to(output_dir) or resolved.is_relative_to(workspace)):
            continue
        shutil.copyfile(resolved, target_tex)
        sibling_bib = resolved.with_name(f"{stem}.bib")
        target_bib = output_dir / f"{stem}.bib"
        if (
            not target_bib.is_file()
            and sibling_bib.is_file()
            and not sibling_bib.is_symlink()
        ):
            shutil.copyfile(sibling_bib, target_bib)
        return


def _draft_prompt(
    request: PaperGenerationRequest,
    *,
    workspace: Path,
    output_dir: Path,
    working_dir: Path,
    inventory: list[str],
    figures: list[str],
    inline_evidence: str,
    mcp_attached: bool,
) -> str:
    stem = Path(request.main_tex).stem
    tex_target = output_dir / request.main_tex
    bib_target = output_dir / f"{stem}.bib"

    title_line = (
        f"Requested paper title: {request.title}\n" if request.title else ""
    )
    file_list = "\n".join(f"- {entry}" for entry in inventory[:40]) or "- (no files found)"
    sections = [
        "# Draft a Compilable LaTeX Research Paper",
        (
            f"{title_line}"
            f"Research benchmark/category: {request.category}/{request.instance_id}\n"
            f"Your current working directory: {working_dir}\n"
            f"Source research workspace: {workspace}\n"
            f"LaTeX output directory: {output_dir}\n"
            f"Exact path for main LaTeX file (do not nest an extra subdirectory): {tex_target}\n"
            f"Exact path for BibTeX bibliography file: {bib_target}"
        ),
        "## Workspace evidence files\n" + file_list,
    ]
    if figures:
        sections.append(
            "## Copied figure assets available relative to the LaTeX output directory\n"
            + "\n".join(f"- {item}" for item in figures)
        )
    if inline_evidence:
        sections.append(
            "## Grounded evidence excerpts from the research workspace\n"
            + inline_evidence
        )
    if mcp_attached:
        sections.append(
            "The ai-researcher MCP server is attached to the source research workspace "
            "(read_workspace_file, list_workspace_files, arxiv_paper_search, scientific_search). "
            "Use it to verify any detail or citation before writing."
        )
    sections.append(
        "## Hard requirements\n"
        f"1. Write a complete, self-contained, publication-style LaTeX manuscript to the exact path `{tex_target}` "
        f"and matching BibTeX entries to `{bib_target}`.\n"
        "2. Use only standard TeX Live packages (`article`, `fontenc`, `inputenc`, `geometry`, `amsmath`, "
        "`amssymb`, `booktabs`, `graphicx`, `hyperref`, `natbib`, `microtype`). Do NOT require custom `.sty` files.\n"
        "3. Structure the manuscript cleanly: Title, Author, Abstract, Introduction, Related Work, "
        "Method, Experimental Setup and Results (include a `booktabs` table of actual measured metrics "
        "and include copied figure assets via `\\includegraphics` when relevant), "
        "Discussion and Limitations, Conclusion, and References (`\\bibliographystyle{plainnat}` and "
        f"`\\bibliography{{{stem}}}` matching every `\\cite`/`\\citep`/`\\citet` key in `{bib_target}`).\n"
        "4. Ground every reported metric, hyperparameter, dataset, baseline, and limitation strictly "
        "in the workspace files. Never invent numbers, significance tests, or unverified citations. "
        "Clearly distinguish observed measurements from untested scope.\n"
        "5. Ensure clean `pdflatex` + `bibtex` compilation: escape `%`, `_`, `&`, `#`, `$` in prose, "
        "and use LaTeX math commands (`$\\varepsilon$`, `$\\ge$`, `$\\to$`, `$\\pm$`) instead of raw Unicode symbols.\n"
        "6. Do NOT wrap `.tex` or `.bib` files in Markdown code fences. Return a brief confirmation summary once written."
    )
    return "\n\n".join(sections)


def _repair_prompt(
    request: PaperGenerationRequest,
    *,
    output_dir: Path,
    working_dir: Path,
    compile_result: LatexCompileResult,
    attempt: int,
) -> str:
    stem = Path(request.main_tex).stem
    tex_target = output_dir / request.main_tex
    bib_target = output_dir / f"{stem}.bib"

    return (
        f"# LaTeX Compilation Repair (Attempt {attempt}/{request.max_repair_attempts})\n\n"
        f"Compilation failed during `{compile_result.step}`: {compile_result.error}\n\n"
        f"Your working directory is `{working_dir}`.\n"
        f"Fix `{tex_target}` (and `{bib_target}` if BibTeX reported an error) so `pdflatex` and `bibtex` "
        "compile cleanly with `-no-shell-escape -halt-on-error -interaction=nonstopmode`.\n"
        "Do NOT alter or fabricate any experimental numbers or citations.\n\n"
        "## Compiler diagnostics\n"
        f"```text\n{compile_result.log or compile_result.error}\n```"
    )


def generate_paper_with_harness(
    request: PaperGenerationRequest,
    *,
    adapter: HarnessAdapter | None = None,
    env: Mapping[str, str] | None = None,
    on_event: HarnessEventCallback | None = None,
) -> PaperGenerationResult:
    """Draft, compile, and optionally self-repair a LaTeX paper PDF using a research harness."""
    started = perf_counter()
    workspace = request.workspace.expanduser().resolve()
    if not workspace.is_dir():
        raise ValueError(f"Paper workspace directory does not exist: {workspace}")
    if not shutil.which("pdflatex"):
        raise RuntimeError(
            "Paper generation requires pdflatex. Install a TeX distribution such as TeX Live."
        )
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.tex", request.main_tex):
        raise ValueError("main_tex must be a simple .tex filename without path separators.")
    max_repairs = parse_repair_attempts(request.max_repair_attempts)

    output_dir = request.output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(request.main_tex).stem
    tex_path = output_dir / request.main_tex
    bib_path = output_dir / f"{stem}.bib"

    effective_env = os.environ if env is None else env
    if adapter is not None:
        active_adapter = copy(adapter)
    else:
        config = HarnessConfig.from_env({**effective_env, "AGENT_HARNESS": request.harness})
        active_adapter = create_harness(
            request.harness, config=replace(config, workplace=workspace), env=effective_env
        )

    base_config = active_adapter.config
    child_env = {**(env or {}), **base_config.env_overrides}
    servers = deepcopy(base_config.mcp_servers)
    if (
        request.attach_mcp
        and active_adapter.capabilities.supports_mcp
        and _MCP_SERVER not in servers
    ):
        scientific = build_mcp_server_config(
            workspace=workspace, allow_exec=request.allow_mcp_exec
        )
        server = scientific[_MCP_SERVER]
        for directory in request.extra_skill_dirs:
            server["args"].extend(("--skills-dir", str(directory.expanduser().resolve())))
        python_path = child_env.get("PYTHONPATH", effective_env.get("PYTHONPATH", ""))
        server["env"] = {
            "PYTHONPATH": os.pathsep.join(filter(None, (str(PROJECT_ROOT), python_path)))
        }
        servers.update(scientific)

    mcp_attached = active_adapter.capabilities.supports_mcp and _MCP_SERVER in servers
    credentials = credential_pattern(
        os.environ, child_env, *_mcp_credentials(servers)
    )
    tracker = get_active_tracker()
    log_path = request.log_path.expanduser().absolute() if request.log_path is not None else None

    def log(message: str) -> None:
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as stream:
                stream.write(redact(f"[{active_adapter.name}] {message}", credentials) + "\n")

    def publish(event: HarnessEvent) -> None:
        if on_event is not None:
            on_event(
                replace(
                    event,
                    harness=redact(event.harness, credentials),
                    content=redact(event.content, credentials),
                    data=redact(event.data, credentials, keys=True),
                )
            )

    workspace_files = _safe_workspace_files(workspace, output_dir)
    inventory = [
        f"{path.relative_to(workspace).as_posix()} ({path.stat().st_size:,} bytes)"
        for path in workspace_files
    ]
    figures = _copy_workspace_figures(workspace, workspace_files, output_dir)
    output_inside_workspace = output_dir.is_relative_to(workspace)
    working_dir = workspace if output_inside_workspace else output_dir
    inline_evidence = _collect_inline_evidence(workspace, credentials)

    skills = skills_for_stage("paper", extra_dirs=request.extra_skill_dirs)
    skill_paths = tuple(dict.fromkeys(map(_skill_file, (*base_config.skill_paths, *skills))))
    active_adapter.config = replace(
        base_config,
        workplace=working_dir,
        skill_paths=skill_paths,
        mcp_servers=deepcopy(servers),
        env_overrides=child_env.copy(),
    )

    def finalize(
        status: str,
        *,
        pdf_path: Path | None = None,
        repair_attempts: int = 0,
        session_id: str | None = None,
        compile_result: LatexCompileResult | None = None,
        error: str | None = None,
    ) -> PaperGenerationResult:
        usage_snapshot = (
            redact(tracker.snapshot(), credentials, keys=True)
            if tracker is not None
            else None
        )
        metadata: dict[str, Any] = {
            "mcp_attached": mcp_attached,
            "figures_copied": figures,
        }
        if error:
            metadata["error"] = redact(error, credentials)
        published_copy: str | None = None
        if status == "completed" and pdf_path is not None and request.publish_pdf_path is not None:
            target = request.publish_pdf_path.expanduser().resolve()
            if target != pdf_path:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(pdf_path, target)
            published_copy = str(target)
            metadata["published_pdf"] = published_copy

        manifest_path = output_dir / "paper_manifest.json"
        result = PaperGenerationResult(
            harness=active_adapter.name,
            status=status,
            workspace=str(workspace),
            output_dir=str(output_dir),
            tex_path=str(tex_path),
            bib_path=str(bib_path) if bib_path.is_file() else None,
            pdf_path=str(pdf_path) if pdf_path is not None else None,
            repair_attempts=repair_attempts,
            duration_seconds=perf_counter() - started,
            session_id=redact(session_id, credentials),
            compile_step=compile_result.step if compile_result is not None else "",
            compile_log=redact(compile_result.log, credentials)
            if compile_result is not None
            else "",
            manifest_path=str(manifest_path),
            usage_snapshot=usage_snapshot,
            metadata=redact(metadata, credentials, keys=True),
        )
        result._credentials = credentials
        atomic_write_text(
            manifest_path,
            json.dumps(result.to_dict(), indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        )
        return result

    draft_prompt = _draft_prompt(
        request,
        workspace=workspace,
        output_dir=output_dir,
        working_dir=working_dir,
        inventory=inventory,
        figures=figures,
        inline_evidence=inline_evidence,
        mcp_attached=mcp_attached,
    )
    log(f"paper drafting started (workspace: {workspace.name}).")
    session_id: str | None = None
    try:
        draft_result = active_adapter.run_task(
            HarnessTask(
                prompt=draft_prompt,
                stage="paper",
                working_dir=working_dir,
                expected_artifacts=(request.main_tex,),
            ),
            on_event=publish if on_event is not None else None,
        )
    except BudgetExceededError as error:
        log(f"paper drafting stopped: {error}")
        finalize("budget_exceeded", error=str(error))
        raise
    except HarnessError as error:
        log(f"paper drafting failed: {error}")
        return finalize("failed", error=str(error))

    session_id = draft_result.session_id
    if not draft_result.ok:
        detail = (
            draft_result.metadata.get("error")
            or draft_result.output_text.strip()
            or f"exit code {draft_result.exit_code}"
        )
        log(f"paper drafting failed: {detail}")
        return finalize("failed", session_id=session_id, error=detail)

    _recover_misplaced_tex_files(output_dir, workspace, request.main_tex)
    _clean_generated_sources(output_dir, bib_path)
    log(f"compiling LaTeX ({request.main_tex}).")
    compile_result = compile_latex_detailed(output_dir, request.main_tex)
    repairs = 0

    while not compile_result.ok and repairs < max_repairs:
        repairs += 1
        log(
            f"LaTeX compilation failed ({compile_result.step}); "
            f"starting repair attempt {repairs}/{max_repairs}."
        )
        repair_task = HarnessTask(
            prompt=_repair_prompt(
                request,
                output_dir=output_dir,
                working_dir=working_dir,
                compile_result=compile_result,
                attempt=repairs,
            ),
            stage="paper",
            working_dir=working_dir,
            expected_artifacts=(request.main_tex,),
            resume_session_id=session_id
            if active_adapter.capabilities.supports_resume
            else None,
        )
        try:
            repair_result = active_adapter.run_task(
                repair_task,
                on_event=publish if on_event is not None else None,
            )
        except BudgetExceededError as error:
            log(f"paper repair stopped: {error}")
            finalize(
                "budget_exceeded",
                repair_attempts=repairs,
                session_id=session_id,
                compile_result=compile_result,
                error=str(error),
            )
            raise
        except HarnessError as error:
            log(f"paper repair failed: {error}")
            return finalize(
                "failed",
                repair_attempts=repairs,
                session_id=session_id,
                compile_result=compile_result,
                error=str(error),
            )

        session_id = repair_result.session_id or session_id
        if not repair_result.ok:
            detail = (
                repair_result.metadata.get("error")
                or repair_result.output_text.strip()
                or f"exit code {repair_result.exit_code}"
            )
            log(f"paper repair failed: {detail}")
            return finalize(
                "failed",
                repair_attempts=repairs,
                session_id=session_id,
                compile_result=compile_result,
                error=detail,
            )
        _recover_misplaced_tex_files(output_dir, workspace, request.main_tex)
        _clean_generated_sources(output_dir, bib_path)
        log(f"re-compiling LaTeX after repair {repairs}/{max_repairs}.")
        compile_result = compile_latex_detailed(output_dir, request.main_tex)

    if not compile_result.ok:
        log(f"LaTeX compilation failed: {compile_result.error}")
        return finalize(
            "failed",
            repair_attempts=repairs,
            session_id=session_id,
            compile_result=compile_result,
            error=compile_result.error,
        )

    assert compile_result.pdf_path is not None
    log(f"paper PDF compiled: {compile_result.pdf_path}")
    return finalize(
        "completed",
        pdf_path=compile_result.pdf_path,
        repair_attempts=repairs,
        session_id=session_id,
        compile_result=compile_result,
    )

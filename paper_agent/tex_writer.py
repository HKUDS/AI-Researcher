import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)
DEFAULT_COMPILE_TIMEOUT = 120


@dataclass(frozen=True)
class LatexCompileResult:
    ok: bool
    pdf_path: Path | None = None
    step: str = ""
    log: str = ""
    error: str = ""


def _summarize_latex_log(stdout: str, stderr: str, log_path: Path | None = None) -> str:
    """Extract focused compiler diagnostics without flooding repair prompts."""
    chunks: list[str] = []
    if log_path is not None and log_path.is_file():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        highlights: list[str] = []
        for idx, line in enumerate(lines):
            if line.startswith("!") or "Undefined control sequence" in line or "Fatal error" in line:
                highlights.extend(lines[max(0, idx - 1) : min(len(lines), idx + 5)])
                highlights.append("---")
        if highlights:
            chunks.append("\n".join(highlights[-80:]))
    combined = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if combined:
        chunks.append(combined[-3500:])
    return "\n\n".join(chunks)[-4000:]


def _aux_needs_bibtex(aux_path: Path) -> bool:
    if not aux_path.is_file():
        return False
    try:
        text = aux_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "\\bibdata{" in text


def compile_latex_detailed(
    project_dir: str | Path,
    main_tex_file: str,
    *,
    timeout: int = DEFAULT_COMPILE_TIMEOUT,
) -> LatexCompileResult:
    """Compile a LaTeX project in an isolated temp directory and return structured diagnostics."""
    project_path = Path(project_dir).resolve()
    tex_path = (project_path / main_tex_file).resolve()
    if not tex_path.is_relative_to(project_path) or not tex_path.is_file():
        return LatexCompileResult(
            ok=False,
            step="preflight",
            error=(
                f"Main LaTeX file '{main_tex_file}' was not found at expected path "
                f"'{project_path / main_tex_file}'."
            ),
        )
    stem = tex_path.stem
    if not shutil.which("pdflatex"):
        return LatexCompileResult(
            ok=False,
            step="preflight",
            error="pdflatex is required. Install a TeX distribution such as TeX Live.",
        )
    try:
        with tempfile.TemporaryDirectory(dir=project_path) as output:
            output_dir = Path(output)
            command = [
                "pdflatex",
                "-no-shell-escape",
                "-halt-on-error",
                "-interaction=nonstopmode",
                f"-output-directory={output}",
                tex_path.name,
            ]
            result = subprocess.run(
                command,
                cwd=project_path,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
            if result.returncode:
                return LatexCompileResult(
                    ok=False,
                    step="pdflatex (pass 1)",
                    log=_summarize_latex_log(
                        result.stdout, result.stderr, output_dir / f"{stem}.log"
                    ),
                    error=f"pdflatex failed on pass 1 with exit code {result.returncode}.",
                )

            bib_source = project_path / f"{stem}.bib"
            if bib_source.is_file() and _aux_needs_bibtex(output_dir / f"{stem}.aux"):
                if not shutil.which("bibtex"):
                    return LatexCompileResult(
                        ok=False,
                        step="bibtex",
                        error="bibtex is required to process the bibliography. Install a TeX distribution such as TeX Live.",
                    )
                shutil.copyfile(bib_source, output_dir / f"{stem}.bib")
                bib_result = subprocess.run(
                    ["bibtex", stem],
                    cwd=output_dir,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                )
                if bib_result.returncode:
                    return LatexCompileResult(
                        ok=False,
                        step="bibtex",
                        log=_summarize_latex_log(
                            bib_result.stdout, bib_result.stderr, output_dir / f"{stem}.blg"
                        ),
                        error=f"bibtex failed with exit code {bib_result.returncode}.",
                    )

            for pass_num in (2, 3):
                result = subprocess.run(
                    command,
                    cwd=project_path,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=timeout,
                )
                if result.returncode:
                    return LatexCompileResult(
                        ok=False,
                        step=f"pdflatex (pass {pass_num})",
                        log=_summarize_latex_log(
                            result.stdout, result.stderr, output_dir / f"{stem}.log"
                        ),
                        error=f"pdflatex failed on pass {pass_num} with exit code {result.returncode}.",
                    )

            built_pdf = output_dir / f"{stem}.pdf"
            if not built_pdf.is_file() or not built_pdf.read_bytes().startswith(b"%PDF-"):
                return LatexCompileResult(
                    ok=False,
                    step="verify",
                    log=_summarize_latex_log(
                        result.stdout, result.stderr, output_dir / f"{stem}.log"
                    ),
                    error="pdflatex exited cleanly but did not produce a valid PDF file.",
                )
            published_pdf = project_path / f"{stem}.pdf"
            built_pdf.replace(published_pdf)
            return LatexCompileResult(
                ok=True,
                pdf_path=published_pdf,
                step="completed",
                log=_summarize_latex_log(result.stdout, result.stderr),
            )
    except subprocess.TimeoutExpired:
        return LatexCompileResult(
            ok=False,
            step="timeout",
            error=f"LaTeX compilation timed out after {timeout} seconds.",
        )
    except OSError as error:
        return LatexCompileResult(
            ok=False,
            step="os",
            error=f"Could not compile the paper: {error}",
        )


def compile_latex_project(project_dir, main_tex_file):
    """Compile into a temporary directory and publish the PDF only on success."""
    result = compile_latex_detailed(project_dir, main_tex_file)
    if not result.ok:
        if result.log:
            logger.error("%s\n%s", result.error, result.log)
        else:
            logger.error("%s", result.error)
        return False
    return True

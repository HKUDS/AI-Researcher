import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)


def compile_latex_project(project_dir, main_tex_file):
    """Compile into a temporary directory and publish the PDF only on success."""
    project_dir = Path(project_dir).resolve()
    stem = Path(main_tex_file).stem
    if not shutil.which("pdflatex"):
        logger.error("pdflatex is required. Install a TeX distribution such as TeX Live.")
        return False
    try:
        with tempfile.TemporaryDirectory(dir=project_dir) as output:
            command = ["pdflatex", "-no-shell-escape", "-halt-on-error", "-interaction=nonstopmode",
                       f"-output-directory={output}", main_tex_file]
            result = subprocess.run(command, cwd=project_dir, capture_output=True, text=True)
            if result.returncode:
                logger.error("LaTeX compilation failed:\n%s", result.stdout[-4000:])
                return False

            if (project_dir / f"{stem}.bib").is_file():
                # The .aux file is private to this build; run BibTeX there as well.
                shutil.copyfile(project_dir / f"{stem}.bib", Path(output) / f"{stem}.bib")
                result = subprocess.run(["bibtex", stem], cwd=output, capture_output=True, text=True)
                if result.returncode:
                    logger.error("BibTeX compilation failed:\n%s", result.stdout[-4000:])
                    return False

            for _ in range(2):
                result = subprocess.run(command, cwd=project_dir, capture_output=True, text=True)
                if result.returncode:
                    logger.error("LaTeX compilation failed:\n%s", result.stdout[-4000:])
                    return False
            (Path(output) / f"{stem}.pdf").replace(project_dir / f"{stem}.pdf")
    except OSError as error:
        logger.error("Could not compile the paper: %s", error)
        return False
    return True

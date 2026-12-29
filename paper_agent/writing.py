import argparse
import asyncio
import logging
import shutil
from pathlib import Path

from paper_agent.abstract_composing import abstract_composing
from paper_agent.conclusion_composing import conclusion_composing
from paper_agent.experiments_composing import experiments_composing
from paper_agent.introduction_composing import introduction_composing
from paper_agent.methodology_composing_using_template import methodology_composing
from paper_agent.related_work_composing_using_template import related_work_composing
from paper_agent.section_composer import research_artifacts
from paper_agent.tex_writer import compile_latex_project
from paper_agent.writing_fix import clean_tex_files_in_folder, process_tex_file


logger = logging.getLogger(__name__)
MAIN_TEX = "iclr2025_conference.tex"


def _ensure_master_document(folder):
    path = folder / MAIN_TEX
    if path.exists():
        return
    path.write_text(
        r"""\documentclass{article}
\usepackage{amsmath,amssymb,booktabs,graphicx,hyperref,natbib}
\begin{document}
\input{abstract}
\input{introduction}
\input{related_work}
\input{methodology}
\input{experiments}
\input{conclusion}
\IfFileExists{iclr2025_conference.bib}{%
  \bibliographystyle{plainnat}
  \bibliography{iclr2025_conference}
}{}
\end{document}
""",
        encoding="utf-8",
    )


async def writing(research_field: str, instance_id: str):
    if not shutil.which("pdflatex") or not shutil.which("bibtex"):
        raise RuntimeError("Paper generation requires pdflatex and bibtex. Install a TeX distribution such as TeX Live.")
    research_artifacts(research_field, instance_id)
    for compose in (methodology_composing, related_work_composing, experiments_composing,
                    introduction_composing, conclusion_composing, abstract_composing):
        await compose(research_field, instance_id)

    folder = Path(research_field) / "target_sections" / "_".join(instance_id.lower().split())
    clean_tex_files_in_folder(folder)
    process_tex_file(folder / "related_work.tex", folder / "iclr2025_conference.bib")
    _ensure_master_document(folder)
    pdf = folder / Path(MAIN_TEX).with_suffix(".pdf")
    if not compile_latex_project(folder, MAIN_TEX):
        raise RuntimeError("Paper compilation failed. Check the paper log for details.")
    logger.info("Paper PDF written to %s", pdf)
    return pdf.resolve()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--research_field", default="vq")
    parser.add_argument("--instance_id", default="rotation_vq")
    args = parser.parse_args()
    asyncio.run(writing(args.research_field, args.instance_id))

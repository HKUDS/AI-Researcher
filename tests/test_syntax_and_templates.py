import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECTIONS = (
    "abstract",
    "conclusion",
    "experiments",
    "introduction",
    "methodology",
    "preliminaries",
    "related_work",
)


def test_python_sources_compile():
    scripts = list(ROOT.glob("*.py"))
    for package in ("research_agent", "paper_agent"):
        scripts.extend((ROOT / package).rglob("*.py"))

    for script in sorted(scripts):
        # Compile without imports or writing bytecode into the checkout.
        compile(script.read_bytes(), script.relative_to(ROOT).as_posix(), "exec")


@pytest.mark.parametrize("field", ["diffu_flow", "gnn", "rec", "vq"])
def test_writing_template_names_are_portable(field):
    template_root = ROOT / "paper_agent" / field / "writing_templates"
    for section in SECTIONS:
        section_dir = template_root / section
        templates = list(section_dir.glob("*_template.txt"))
        assert templates, f"No templates for {field}/{section}"
        for template in templates:
            assert template.is_file()
            assert template.name.endswith(f"_{section}_template.txt")
            assert not re.search(r'[:*?"<>|\\\x00-\x1f]', template.name), template.name

"""Discover and load Markdown skills for scientific workflows."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

STAGES = ("survey", "idea", "plan", "implement", "experiment", "paper")
_BUNDLED_SKILLS = Path(__file__).resolve().parent


@dataclass(frozen=True)
class SkillMetadata:
    name: str
    description: str
    stage: str
    tags: tuple[str, ...]
    tools: tuple[str, ...]
    path: Path

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "stage": self.stage,
            "tags": list(self.tags),
            "tools": list(self.tools),
            "path": str(self.path),
        }


def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse leading frontmatter with string scalars and inline lists."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return {}, text

    metadata: dict[str, Any] = {}
    for index, line in enumerate(lines[1:], start=1):
        line = line.strip()
        if line == "---":
            return metadata, "".join(lines[index + 1 :]).lstrip("\r\n")
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if not separator or not key or key in metadata:
            raise ValueError(f"Invalid skill frontmatter field on line {index + 1}.")
        if value.startswith("["):
            if not value.endswith("]"):
                raise ValueError(
                    f"Unclosed skill frontmatter list on line {index + 1}."
                )
            items = value[1:-1].strip()
            metadata[key] = (
                [
                    _unquote(item)
                    for item in re.split(r""",(?=(?:[^"']|"[^"]*"|'[^']*')*$)""", items)
                ]
                if items
                else []
            )
        else:
            metadata[key] = _unquote(value)
    raise ValueError("Skill frontmatter is missing its closing delimiter.")


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        return value[1:-1]
    return value


def _read_metadata(path: Path) -> SkillMetadata:
    try:
        metadata, _ = parse_skill_frontmatter(path.read_text(encoding="utf-8"))
        name = metadata.get("name")
        description = metadata.get("description")
        stage = metadata.get("stage")
        if not isinstance(name, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]*", name
        ):
            raise ValueError(
                "Expected a skill name made of letters, digits, dots, hyphens, or underscores."
            )
        if not isinstance(description, str) or not description.strip():
            raise ValueError("Expected a nonempty skill description.")
        if stage not in STAGES:
            raise ValueError(f"Expected a skill stage from {', '.join(STAGES)}.")
        tags, tools = (metadata.get(field, []) for field in ("tags", "tools"))
        if not all(
            isinstance(values, list) and all(values) for values in (tags, tools)
        ):
            raise ValueError("Expected inline lists for skill tags and tools.")
    except ValueError as error:
        raise ValueError(f"Invalid skill metadata in {path}: {error}") from None
    return SkillMetadata(name, description, stage, tuple(tags), tuple(tools), path)


def discover_skills(extra_dirs: Sequence[Path] = ()) -> list[SkillMetadata]:
    """Discover skills in catalog roots or individual skill directories."""
    skills: dict[str, SkillMetadata] = {}
    for directory in (_BUNDLED_SKILLS, *extra_dirs):
        directory = directory.expanduser().resolve()
        files = [directory / "SKILL.md", *sorted(directory.glob("*/SKILL.md"))]
        for path in files:
            if path.is_file():
                skill = _read_metadata(path)
                skills[skill.name] = skill
    return [skills[name] for name in sorted(skills)]


def get_skill(name: str, extra_dirs: Sequence[Path] = ()) -> SkillMetadata:
    for skill in discover_skills(extra_dirs):
        if skill.name == name:
            return skill
    raise ValueError(f"Unknown scientific skill {name!r}.")


def load_skill_content(
    name: str, *, include_frontmatter: bool = False, extra_dirs: Sequence[Path] = ()
) -> str:
    with get_skill(name, extra_dirs).path.open(encoding="utf-8", newline="") as stream:
        text = stream.read()
    return text if include_frontmatter else parse_skill_frontmatter(text)[1]


def skills_for_stage(stage: str, extra_dirs: Sequence[Path] = ()) -> tuple[Path, ...]:
    return tuple(
        skill.path for skill in discover_skills(extra_dirs) if skill.stage == stage
    )

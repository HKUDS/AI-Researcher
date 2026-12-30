"""Bundled Markdown skills for research harnesses and MCP clients."""

from .catalog import (
    STAGES,
    SkillMetadata,
    discover_skills,
    get_skill,
    load_skill_content,
    parse_skill_frontmatter,
    skills_for_stage,
)

__all__ = [
    "STAGES",
    "SkillMetadata",
    "discover_skills",
    "get_skill",
    "load_skill_content",
    "parse_skill_frontmatter",
    "skills_for_stage",
]

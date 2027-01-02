"""Shared names and defaults for the research launchers."""

import re
from collections.abc import Mapping
from pathlib import Path

DEFAULT_CATEGORY = "vq"
DEFAULT_INSTANCE_ID = "one_layer_vq"
DETAILED_IDEA_MODE = "Detailed Idea Description"
REFERENCE_IDEA_MODE = "Reference-Based Ideation"
PAPER_MODE = "Paper Generation Agent"
RUN_MODES = {
    "plan": DETAILED_IDEA_MODE,
    "idea": REFERENCE_IDEA_MODE,
    "detailed": DETAILED_IDEA_MODE,
    "reference": REFERENCE_IDEA_MODE,
}


def validate_selection(*values: str) -> None:
    if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value) for value in values):
        raise ValueError(
            "CATEGORY and INSTANCE_ID must be simple names without path separators."
        )


def resolve_research_harness(name: str, env: Mapping[str, str] | None = None) -> str:
    from research_agent.harness import DEFAULT_HARNESS, create_harness

    if name == DEFAULT_HARNESS:
        return name
    return create_harness(name, env=env).name


def harness_workflow_options(env: Mapping[str, str]) -> dict:
    """Read the stage, skill, and MCP settings shared by the launchers."""
    from research_agent.harness import parse_stage_selection

    skill_dir = env.get("HARNESS_SKILLS_DIR", "").strip()
    return {
        "stages": parse_stage_selection(env.get("HARNESS_STAGES")),
        "extra_skill_dirs": (Path(skill_dir),) if skill_dir else (),
        "attach_mcp": _env_switch(env, "HARNESS_ATTACH_MCP", default=True),
        "allow_mcp_exec": _env_switch(env, "HARNESS_MCP_ALLOW_EXEC", default=False),
    }


def _env_switch(env: Mapping[str, str], name: str, *, default: bool) -> bool:
    value = env.get(name, "").strip().lower()
    if not value:
        return default
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be true or false.")

"""Shared names and defaults for the research launchers."""

import re
from collections.abc import Mapping

from research_agent.harness import (
    DEFAULT_HARNESS,
    HarnessUnavailableError,
    create_harness,
)

DEFAULT_CATEGORY = "vq"
DEFAULT_INSTANCE_ID = "one_layer_vq"
DETAILED_IDEA_MODE = "Detailed Idea Description"
REFERENCE_IDEA_MODE = "Reference-Based Ideation"
PAPER_MODE = "Paper Generation Agent"


def validate_selection(*values: str) -> None:
    if any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value) for value in values):
        raise ValueError(
            "CATEGORY and INSTANCE_ID must be simple names without path separators."
        )


def resolve_research_harness(name: str, env: Mapping[str, str] | None = None) -> str:
    if name == DEFAULT_HARNESS:
        return name
    effective = create_harness(name, env=env).name
    if effective != DEFAULT_HARNESS:
        raise HarnessUnavailableError(
            f"Harness {effective!r} is available through the adapter API. "
            "Set AGENT_HARNESS=builtin for the research workflow."
        )
    return effective

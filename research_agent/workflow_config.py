"""Shared names and defaults for the research launchers."""

import re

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

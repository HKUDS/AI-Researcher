"""Standalone entry point for paper generation."""

from collections.abc import Sequence

from research_agent.cli import add_paper_arguments, command_parser, dispatch


def cli(argv: Sequence[str] | None = None) -> int:
    parser = command_parser(
        "paper-agent", "Generate a paper from AI-Researcher output."
    )
    add_paper_arguments(parser)
    return dispatch(parser, argv)

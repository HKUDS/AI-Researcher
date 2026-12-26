"""Inspect bundled benchmark instances or run the dataset collection scripts."""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from research_agent.cli import CLIError, command_parser, dispatch, print_report
from research_agent.workflow_config import validate_selection

BENCHMARK_ROOT = Path(__file__).resolve().parents[1] / "benchmark" / "final"
SCRIPT_ROOT = Path(__file__).resolve().parent
SCRIPTS = {
    "crawl": (
        "0_crawl_paper.py",
        "Set OPENAI_API_KEY and provide paper titles in papers_to_search.",
    ),
    "graph": (
        "1_create_inno_graph.py",
        'Set OPENAI_API_KEY, install the rag extra with pip install "ai-researcher[rag]", and run benchmark crawl first.',
    ),
}


def _load_instance(category: str, instance_id: str) -> dict:
    path = BENCHMARK_ROOT / category / f"{instance_id}.json"
    try:
        validate_selection(category, instance_id)
        if not path.resolve().is_relative_to(BENCHMARK_ROOT.resolve()):
            raise ValueError(
                "The benchmark instance must be inside the benchmark directory."
            )
    except ValueError as error:
        raise CLIError(str(error)) from None

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        papers = data.get("source_papers", [])
        if not isinstance(papers, list) or any(
            not isinstance(paper, dict) for paper in papers
        ):
            raise ValueError
    except FileNotFoundError:
        raise CLIError(
            "Benchmark instance not found. Use benchmark list to see available instances."
        ) from None
    except (OSError, ValueError):
        raise CLIError("Could not read the benchmark instance JSON.") from None
    return data


def _summary(category: str, instance_id: str, data: dict) -> dict:
    return {
        "category": category,
        "instance_id": instance_id,
        "task_count": sum(key in data for key in ("task1", "task2")),
        "source_paper_count": len(data.get("source_papers", [])),
    }


def _list(args: argparse.Namespace) -> int:
    if not BENCHMARK_ROOT.is_dir():
        raise CLIError("The bundled benchmark directory was not found.")
    folder = BENCHMARK_ROOT
    if args.category is not None:
        try:
            validate_selection(args.category)
        except ValueError as error:
            raise CLIError(str(error)) from None
        folder /= args.category
        if not folder.is_dir():
            raise CLIError("Benchmark category not found.")

    paths = folder.glob("*.json" if args.category is not None else "*/*.json")
    rows = [
        _summary(
            path.parent.name, path.stem, _load_instance(path.parent.name, path.stem)
        )
        for path in sorted(paths)
    ]
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(
            f"{'Category':<16} {'Instance ID':<28} {'Tasks':>5} {'Source papers':>13}"
        )
        for row in rows:
            print(
                f"{row['category']:<16} {row['instance_id']:<28} "
                f"{row['task_count']:>5} {row['source_paper_count']:>13}"
            )
    return 0


def _show(args: argparse.Namespace) -> int:
    data = _load_instance(args.category, args.instance_id)
    report = {
        **_summary(args.category, args.instance_id, data),
        "title": data.get("target"),
        "url": data.get("url"),
        "source_papers": [
            paper.get("title") or paper.get("reference")
            for paper in data.get("source_papers", [])
        ],
        "tasks": [key for key in ("task1", "task2") if key in data],
    }
    if "reference_codebases" in data:
        report["reference_codebases"] = data["reference_codebases"]
    print_report(report, as_json=args.json, title="Benchmark instance")
    return 0


def _run_script(args: argparse.Namespace) -> int:
    script, prerequisites = SCRIPTS[args.command]
    path = SCRIPT_ROOT / script
    if args.dry_run:
        print_report(
            {
                "python": sys.executable,
                "script": str(path),
                "working_directory": str(SCRIPT_ROOT),
                "prerequisites": prerequisites,
            },
            as_json=False,
            title=f"Benchmark {args.command} plan",
        )
        return 0

    # The legacy scripts use absolute package imports and resolve input paths from their working directory.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(SCRIPT_ROOT.parent), env.get("PYTHONPATH")))
    )
    try:
        result = subprocess.run(
            [sys.executable, str(path)], cwd=SCRIPT_ROOT, env=env, check=False
        )
    except OSError:
        raise CLIError("Could not start the benchmark script.") from None
    return result.returncode


def cli(argv: Sequence[str] | None = None) -> int:
    parser = command_parser(
        "benchmark", "Inspect and collect AI-Researcher benchmarks."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    listing = commands.add_parser("list", help="List bundled benchmark instances.")
    listing.add_argument("--category", help="Only list instances from this category.")
    listing.add_argument("--json", action="store_true")
    listing.set_defaults(handler=_list)

    show = commands.add_parser(
        "show", help="Show the metadata for a benchmark instance."
    )
    show.add_argument("category")
    show.add_argument("instance_id")
    show.add_argument("--json", action="store_true")
    show.set_defaults(handler=_show)

    for command in SCRIPTS:
        script = commands.add_parser(
            command, help=f"Run the benchmark {command} script."
        )
        script.add_argument(
            "--dry-run",
            action="store_true",
            help="Show the script path and prerequisites.",
        )
        script.set_defaults(handler=_run_script)
    return dispatch(parser, argv)

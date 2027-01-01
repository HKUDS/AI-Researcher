"""Scientific tools exposed by the MCP server."""

import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from research_agent.diagnostics import credential_pattern, redact
from research_agent.skills import discover_skills, load_skill_content

from .workspace import list_workspace_files as _list_workspace_files
from .workspace import read_workspace_file as _read_workspace_file


@dataclass(frozen=True)
class McpToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[Mapping[str, Any]], Any]
    annotations: dict[str, bool] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }
        if self.annotations is not None:
            payload["annotations"] = dict(self.annotations)
        return payload


class ScientificToolRegistry(Mapping[str, McpToolSpec]):
    """Look up tool specifications by name and list their MCP descriptors."""

    def __init__(self, tools: Sequence[McpToolSpec]) -> None:
        self._tools = {tool.name: tool for tool in tools}

    def __getitem__(self, name: str) -> McpToolSpec:
        return self._tools[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._tools)

    def __len__(self) -> int:
        return len(self._tools)

    def list_tools(self) -> list[dict[str, Any]]:
        return [tool.to_dict() for tool in self.values()]


def _tool(
    handler: Callable[[Mapping[str, Any]], Any],
    description: str,
    *,
    required: Sequence[str] = (),
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
    open_world: bool = False,
    **properties: str,
) -> McpToolSpec:
    return McpToolSpec(
        name=handler.__name__,
        description=description,
        input_schema={
            "type": "object",
            "properties": {name: {"type": kind} for name, kind in properties.items()},
            "required": list(required),
            "additionalProperties": False,
        },
        handler=handler,
        annotations={
            "readOnlyHint": read_only,
            "destructiveHint": destructive,
            "idempotentHint": idempotent,
            "openWorldHint": open_world,
        },
    )


def _bounded_int(args: Mapping[str, Any], name: str, default: int, maximum: int) -> int:
    return min(maximum, max(1, args.get(name, default)))


def create_scientific_tools(
    *,
    workspace: Path | None = None,
    allow_exec: bool = False,
    extra_skill_dirs: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
) -> ScientificToolRegistry:
    """Build the scientific tool set for a workspace and skill catalog."""
    workspace = (Path.cwd() if workspace is None else workspace.expanduser()).resolve()
    extra_skill_dirs = tuple(extra_skill_dirs)
    configured_env = dict(os.environ if env is None else env)
    credentials = credential_pattern(configured_env, os.environ)

    def search_papers(args: Mapping[str, Any], default_provider: str | None) -> dict:
        from research_agent.search_providers import DEFAULT_MAX_RESULTS, search

        results, provider, errors = search(
            args["query"],
            providers=args.get("provider", default_provider),
            max_results=_bounded_int(args, "max_results", DEFAULT_MAX_RESULTS, 25),
            env=configured_env,
        )
        return {
            "results": [asdict(result) for result in results],
            "provider": provider,
            "errors": errors,
        }

    def scientific_search(args: Mapping[str, Any]) -> dict:
        return search_papers(args, None)

    def arxiv_paper_search(args: Mapping[str, Any]) -> dict:
        return search_papers(args, "arxiv")

    def list_benchmarks(args: Mapping[str, Any]) -> dict:
        from benchmark_collection.cli import BENCHMARK_ROOT
        from research_agent.workflow_config import validate_selection

        root = BENCHMARK_ROOT.resolve()
        if not root.is_dir():
            raise ValueError("The bundled benchmark directory was not found.")
        category = args.get("category")
        if category is None:
            paths = root.glob("*/*.json")
        else:
            validate_selection(category)
            folder = root / category
            if not folder.resolve().is_relative_to(root) or not folder.is_dir():
                raise ValueError("Benchmark category not found.")
            paths = folder.glob("*.json")

        categories: dict[str, list[str]] = {}
        for path in sorted(paths):
            if path.resolve().is_relative_to(root) and path.is_file():
                categories.setdefault(path.parent.name, []).append(path.stem)
        return {"categories": categories}

    def inspect_benchmark(args: Mapping[str, Any]) -> dict:
        from benchmark_collection.cli import _load_instance

        category, instance_id = args["category"], args["instance_id"]
        data = _load_instance(category, instance_id)
        return {
            "category": category,
            "instance_id": data.get("instance_id", instance_id),
            "url": data.get("url"),
            "source_papers": data.get("source_papers", []),
            "tasks": sorted(key for key in data if re.fullmatch(r"task[0-9]+", key)),
            "reference_codebases": data.get("reference_codebases", []),
        }

    def list_scientific_skills(args: Mapping[str, Any]) -> dict:
        stage = args.get("stage")
        return {
            "skills": [
                skill.to_dict()
                for skill in discover_skills(extra_skill_dirs)
                if stage is None or stage == skill.stage
            ]
        }

    def read_scientific_skill(args: Mapping[str, Any]) -> str:
        return load_skill_content(args["name"], extra_dirs=extra_skill_dirs)

    def list_workspace_files(args: Mapping[str, Any]) -> dict:
        return _list_workspace_files(
            workspace,
            args.get("subdir", "."),
            _bounded_int(args, "max_entries", 100, 1000),
        )

    def read_workspace_file(args: Mapping[str, Any]) -> dict:
        return _read_workspace_file(
            workspace,
            args["path"],
            _bounded_int(args, "max_chars", 20_000, 100_000),
            credentials=credentials,
        )

    def get_runtime_diagnostics(_args: Mapping[str, Any]) -> dict:
        from research_agent.cli import (
            _budget_check,
            _harness_check,
            _llm_check,
            _sandbox_check,
            _search_config,
        )

        return redact(
            {
                "llm": _llm_check(configured_env),
                "search": _search_config(configured_env),
                "sandbox": _sandbox_check(configured_env, check_docker=False),
                "budget": _budget_check(configured_env),
                "harness": _harness_check(configured_env),
            },
            credentials,
        )

    tools = [
        _tool(
            scientific_search,
            "Search web and academic sources using the configured provider chain.",
            required=("query",),
            open_world=True,
            query="string",
            provider="string",
            max_results="integer",
        ),
        _tool(
            arxiv_paper_search,
            "Search arXiv or use the academic provider chain.",
            required=("query",),
            open_world=True,
            query="string",
            provider="string",
            max_results="integer",
        ),
        _tool(
            list_benchmarks,
            "List bundled benchmark instances by category.",
            category="string",
        ),
        _tool(
            inspect_benchmark,
            "Read metadata for a bundled benchmark instance.",
            required=("category", "instance_id"),
            category="string",
            instance_id="string",
        ),
        _tool(
            list_scientific_skills,
            "List scientific skills, optionally filtered by stage.",
            stage="string",
        ),
        _tool(
            read_scientific_skill,
            "Read the Markdown instructions for a scientific skill.",
            required=("name",),
            name="string",
        ),
        _tool(
            list_workspace_files,
            "List files in a workspace subdirectory with an optional entry limit.",
            subdir="string",
            max_entries="integer",
        ),
        _tool(
            read_workspace_file,
            "Read a UTF-8 workspace file with an optional character limit.",
            required=("path",),
            path="string",
            max_chars="integer",
        ),
        _tool(
            get_runtime_diagnostics,
            "Summarize runtime configuration with credentials redacted.",
        ),
    ]

    if allow_exec:

        def run_sandbox_command(args: Mapping[str, Any]) -> dict:
            from research_agent.inno.environment.local_sandbox import (
                LocalSandbox,
                LocalSandboxConfig,
            )

            config = LocalSandboxConfig(
                workplace_name=workspace.name,
                local_root=str(workspace.parent),
                inherit_stdin=False,
            )
            with LocalSandbox(config) as sandbox:
                return sandbox.run_command(
                    args["command"], timeout=_bounded_int(args, "timeout", 60, 600)
                )

        tools.append(
            _tool(
                run_sandbox_command,
                "Run a trusted host shell command with the workspace as its working directory.",
                required=("command",),
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
                command="string",
                timeout="integer",
            )
        )
    return ScientificToolRegistry(tools)

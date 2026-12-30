"""Scientific MCP server and configuration helpers."""

import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from research_agent.diagnostics import credential_pattern, redact
from research_agent.skills import (
    SkillMetadata,
    discover_skills,
    get_skill,
    parse_skill_frontmatter,
)

from .tools import create_scientific_tools

MCP_PROTOCOL_VERSION = "2024-11-05"
_ERROR_MESSAGES = {
    -32700: "Parse error",
    -32600: "Invalid Request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}
_PROPERTY_TYPES = {"string": str, "integer": int}


class _InvalidParams(ValueError):
    """The requested method or tool received invalid parameters."""


def _error(code: int, request_id: Any = None, message: str | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message or _ERROR_MESSAGES[code]},
    }


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}.")


class ScientificMcpServer:
    """Serve scientific tools, skill resources, and skill prompts over JSON-RPC."""

    def __init__(
        self,
        *,
        workspace: Path | None = None,
        allow_exec: bool = False,
        extra_skill_dirs: Sequence[Path] = (),
        env: Mapping[str, str] | None = None,
        credentials: re.Pattern[str] | None = None,
    ) -> None:
        self.extra_skill_dirs = tuple(extra_skill_dirs)
        self.tools = create_scientific_tools(
            workspace=workspace,
            allow_exec=allow_exec,
            extra_skill_dirs=self.extra_skill_dirs,
            env=env,
        )
        self._credentials = credentials or credential_pattern(os.environ, env or {})

    def handle_message(self, message: bytes | str) -> dict | None:
        """Decode a JSON message and return its response, if any."""
        try:
            if isinstance(message, bytes):
                message = message.decode("utf-8")
            request = json.loads(message, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            return _error(-32700)
        return self.handle_request(request)

    def handle_request(self, request: Any) -> dict | None:
        """Handle a decoded JSON-RPC request or notification."""
        if not isinstance(request, dict):
            return _error(-32600)
        request_id = request.get("id")
        if request_id is not None and type(request_id) not in (str, int):
            return _error(-32600)
        method = request.get("method")
        if request.get("jsonrpc") != "2.0" or not isinstance(method, str) or not method:
            return _error(-32600, request_id)
        if "id" not in request:
            return None
        params = request.get("params", {})
        if not isinstance(params, dict):
            return _error(-32602, request_id)
        try:
            result = self._dispatch(method, params)
        except _InvalidParams as error:
            return _error(-32602, request_id, redact(str(error), self._credentials))
        except (OSError, ValueError, RuntimeError):
            return _error(-32603, request_id)
        if result is None:
            return _error(-32601, request_id)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _dispatch(self, method: str, params: dict) -> dict | None:
        match method:
            case "initialize":
                from research_agent.cli import package_version

                return {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
                    "serverInfo": {
                        "name": "ai-researcher-scientific",
                        "version": package_version(),
                    },
                }
            case "ping":
                return {}
            case "tools/list":
                return {"tools": self.tools.list_tools()}
            case "tools/call":
                return self._call_tool(params)
            case "resources/list":
                return {
                    "resources": redact(
                        [
                            {
                                "uri": f"skill://{skill.name}",
                                "name": skill.name,
                                "description": skill.description,
                                "mimeType": "text/markdown",
                            }
                            for skill in discover_skills(self.extra_skill_dirs)
                        ],
                        self._credentials,
                    )
                }
            case "resources/read":
                skill, body = self._read_skill(params.get("uri"), "skill://")
                return {
                    "contents": [
                        {
                            "uri": redact(f"skill://{skill.name}", self._credentials),
                            "mimeType": "text/markdown",
                            "text": redact(body, self._credentials),
                        }
                    ]
                }
            case "prompts/list":
                return {
                    "prompts": redact(
                        [
                            {
                                "name": f"skill:{skill.name}",
                                "description": skill.description,
                                "arguments": [
                                    {
                                        "name": "topic",
                                        "description": "Optional research topic or task focus",
                                        "required": False,
                                    }
                                ],
                            }
                            for skill in discover_skills(self.extra_skill_dirs)
                        ],
                        self._credentials,
                    )
                }
            case "prompts/get":
                arguments = params.get("arguments", {})
                if not isinstance(arguments, dict) or set(arguments) - {"topic"}:
                    raise _InvalidParams(
                        "Expected a prompt arguments object with an optional topic."
                    )
                topic = arguments.get("topic", "")
                if not isinstance(topic, str):
                    raise _InvalidParams("The prompt topic must be a string.")
                skill, body = self._read_skill(params.get("name"), "skill:")
                if topic:
                    body = f"Research topic: {topic}\n\n{body}"
                return {
                    "description": redact(skill.description, self._credentials),
                    "messages": [
                        {
                            "role": "user",
                            "content": {
                                "type": "text",
                                "text": redact(body, self._credentials),
                            },
                        }
                    ],
                }
        return None

    def _read_skill(self, identifier: Any, prefix: str) -> tuple[SkillMetadata, str]:
        if not isinstance(identifier, str) or not identifier.startswith(prefix):
            raise _InvalidParams("Expected a scientific skill identifier.")
        try:
            skill = get_skill(identifier[len(prefix) :], self.extra_skill_dirs)
        except ValueError:
            raise _InvalidParams("Unknown scientific skill.") from None
        with skill.path.open(encoding="utf-8", newline="") as stream:
            _, body = parse_skill_frontmatter(stream.read())
        return skill, body

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str) or name not in self.tools:
            raise _InvalidParams("Unknown or missing tool name.")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise _InvalidParams("Tool arguments must be an object.")
        tool = self.tools[name]
        properties = tool.input_schema["properties"]
        for field in tool.input_schema["required"]:
            if field not in arguments:
                raise _InvalidParams(f"Missing required tool argument {field!r}.")
        for field, value in arguments.items():
            if field not in properties:
                raise _InvalidParams("Unexpected tool argument.")
            kind = properties[field]["type"]
            if type(value) is not _PROPERTY_TYPES[kind]:
                raise _InvalidParams(f"Tool argument {field!r} must be of type {kind}.")

        try:
            result = redact(tool.handler(arguments), self._credentials, keys=True)
            text = (
                result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False, allow_nan=False)
            )
            is_error = False
        except Exception as error:
            message = redact(str(error), self._credentials).strip()
            text = message.split("\n", 1)[0][:300] or "Tool execution failed."
            is_error = True
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    def serve_stdio(
        self, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None
    ) -> int:
        """Read newline or Content-Length messages and reply in the same framing."""
        stdin = sys.stdin.buffer if stdin is None else stdin
        stdout = sys.stdout.buffer if stdout is None else stdout
        while line := stdin.readline():
            if not line.strip():
                continue
            framed = line.lower().startswith((b"content-length:", b"content-type:"))
            payload = _read_frame(stdin, line) if framed else line
            response = (
                self.handle_message(payload) if payload is not None else _error(-32700)
            )
            if response is None:
                continue
            encoded = json.dumps(response, separators=(",", ":")).encode("utf-8")
            if framed:
                stdout.write(
                    f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded
                )
            else:
                stdout.write(encoded + b"\n")
            stdout.flush()
        return 0


def _read_frame(stream: BinaryIO, header: bytes) -> bytes | None:
    length = None
    invalid = False
    while header.strip():
        name, separator, value = header.partition(b":")
        if not separator:
            invalid = True
        if name.lower() == b"content-length":
            value = value.strip()
            if length is not None or not value.isdigit():
                invalid = True
            else:
                try:
                    length = int(value)
                except ValueError:
                    invalid = True
        header = stream.readline()
        if not header:
            return None

    if length is None:
        return None
    payload = bytearray()
    while len(payload) < length:
        chunk = stream.read(min(length - len(payload), 65536))
        if not chunk:
            return None
        payload.extend(chunk)
    return None if invalid else bytes(payload)


def build_mcp_server_config(
    *,
    workspace: Path | None = None,
    allow_exec: bool = False,
    python_executable: str | None = None,
    server_name: str = "ai-researcher",
) -> dict[str, dict[str, Any]]:
    """Build a stdio server configuration for a research harness."""
    args = ["-m", "research_agent", "mcp", "serve"]
    if workspace is not None:
        args.extend(("--workspace", str(workspace.expanduser().resolve())))
    if allow_exec:
        args.append("--allow-exec")
    return {server_name: {"command": python_executable or sys.executable, "args": args}}


def format_mcp_config(
    config: Mapping[str, Mapping[str, Any]], *, fmt: str = "json"
) -> str:
    """Format an MCP server configuration for JSON or Codex TOML."""
    if fmt in {"json", "claude"}:
        return json.dumps(
            {"mcpServers": {name: dict(server) for name, server in config.items()}},
            indent=2,
        )
    if fmt == "codex":
        from research_agent.harness.codex_cli import _toml_value

        def key(value: str) -> str:
            return (
                value if re.fullmatch(r"[A-Za-z0-9_-]+", value) else _toml_value(value)
            )

        return "\n\n".join(
            "\n".join(
                [
                    f"[mcp_servers.{key(name)}]",
                    *(
                        f"{key(field)} = {_toml_value(value)}"
                        for field, value in server.items()
                    ),
                ]
            )
            for name, server in config.items()
        )
    raise ValueError("Choose json, claude, or codex for the MCP configuration format.")

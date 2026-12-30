"""Scientific tools and a stdio MCP server for AI-Researcher."""

from .server import (
    MCP_PROTOCOL_VERSION,
    ScientificMcpServer,
    build_mcp_server_config,
    format_mcp_config,
)
from .tools import McpToolSpec, ScientificToolRegistry, create_scientific_tools

__all__ = [
    "MCP_PROTOCOL_VERSION",
    "McpToolSpec",
    "ScientificMcpServer",
    "ScientificToolRegistry",
    "build_mcp_server_config",
    "create_scientific_tools",
    "format_mcp_config",
]

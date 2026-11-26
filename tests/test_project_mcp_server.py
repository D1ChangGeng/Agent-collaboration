"""Regression tests for MCP server construction without eager runtime evaluation."""
from __future__ import annotations

from types import SimpleNamespace

from runtime.communication_tools import SERVER_INSTRUCTIONS
from runtime.project_mcp_server import create_project_server
from runtime.swarm_mcp_tools import SERVER_INSTRUCTIONS_V3


def test_create_project_server_does_not_call_runtime_provider_eagerly():
    called = False

    def raising_provider():
        nonlocal called
        called = True
        raise PermissionError("A registered MCP connection is required")

    server = create_project_server(runtime_provider=raising_provider)
    assert called is False
    assert server.instructions == SERVER_INSTRUCTIONS_V3


def test_create_project_server_reads_explicit_runtime_catalog_instructions():
    v2_runtime = SimpleNamespace(
        service=SimpleNamespace(catalog={"tools": {"list_projects": {}}})
    )
    server = create_project_server(v2_runtime)
    assert server.instructions == SERVER_INSTRUCTIONS

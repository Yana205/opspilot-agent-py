"""The MCP server, JSON logging and the trace helpers."""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from opspilot import mcp_server
from opspilot.observability import JsonFormatter


def test_tool_functions_can_be_called_directly() -> None:
    assert len(mcp_server.list_scenarios_tool()) == 5
    state = mcp_server.get_k8s_state("checkout-latency", "checkout-api")
    assert state["hpa"]["max_replicas"] == 4
    logs = mcp_server.search_logs("deploy-5xx", "orders-api", level="error", limit=3)
    assert len(logs["lines"]) == 3
    assert "unknown scenario" in mcp_server.query_metrics("nope", "x", "y")["error"]


def payload(result: Any) -> Any:
    """The JSON a tool returned, taken from the text content of an MCP tool result."""
    return json.loads(result.content[0].text)


async def test_in_memory_client_lists_and_calls_the_tools() -> None:
    async with Client(mcp_server.server) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools.tools}
        assert names == {
            "list_scenarios",
            "query_metrics",
            "list_recent_changes",
            "search_logs",
            "get_k8s_state",
            "get_k8s_events",
        }
        metrics_tool = next(tool for tool in tools.tools if tool.name == "query_metrics")
        assert set(metrics_tool.input_schema["required"]) == {"scenario", "service", "metric"}

        result = await client.call_tool("list_recent_changes", {"scenario": "deploy-5xx", "service": "orders-api"})
        assert not result.is_error
        assert any("v3.8.0" in json.dumps(change) for change in payload(result)["changes"])


async def test_server_speaks_mcp_over_stdio() -> None:
    """Start the real server as a subprocess, the way an MCP client such as Claude Desktop does."""
    server = StdioServerParameters(command=sys.executable, args=["-m", "opspilot.mcp_server"])
    async with Client(server) as client:
        result = await client.call_tool("get_k8s_events", {"scenario": "crashloop", "target": "recommendation-svc"})
        assert any(event["reason"] == "OOMKilling" for event in payload(result)["events"])


def test_json_log_lines_carry_extra_fields() -> None:
    record = logging.LogRecord("opspilot", logging.INFO, __file__, 1, "run finished", None, None)
    record.run_id = "abc"
    record.outcome = "resolved"
    line = json.loads(JsonFormatter().format(record))
    assert line["msg"] == "run finished"
    assert line["level"] == "info"
    assert (line["run_id"], line["outcome"]) == ("abc", "resolved")
    assert "ts" in line

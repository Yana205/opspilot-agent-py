"""Read-only observability tools, bound to one simulator instance.

The same five definitions back the LangGraph investigators and the MCP server.
Tool names, descriptions and arguments match the TypeScript OpsPilot.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, ValidationError

from opspilot.sim.simulator import Simulator


class QueryMetricsArgs(BaseModel):
    service: str = Field(description="Service name from the service catalog")
    metric: str = Field(description="Metric name listed for that service in the catalog")
    window_minutes: float | None = Field(default=None, description="How far back to look, 10 to 180. Default 60")


class ListRecentChangesArgs(BaseModel):
    service: str | None = Field(default=None, description="Limit to one service")
    since_minutes: float | None = Field(default=None, description="How far back to look. Default 1440 (24 hours)")


class SearchLogsArgs(BaseModel):
    service: str = Field(description="Service name from the service catalog")
    query: str | None = Field(default=None, description="Words that must all appear in the log line")
    level: str | None = Field(default=None, description="DEBUG, INFO, WARN or ERROR")
    limit: float | None = Field(default=None, description="Max lines to return, 1 to 40. Default 20")
    since_minutes: float | None = Field(default=None, description="How far back to look. Default 90")


class GetK8sStateArgs(BaseModel):
    target: str = Field(description="Workload or node name")


class GetK8sEventsArgs(BaseModel):
    target: str | None = Field(default=None, description="Workload, node or object name")
    since_minutes: float | None = Field(default=None, description="How far back to look. Default 120")


class ToolSpec(BaseModel):
    description: str
    args_model: type[BaseModel]


TOOL_SPECS: dict[str, ToolSpec] = {
    "query_metrics": ToolSpec(
        description=(
            "Fetch a metric time series for a service. Returns [time, value] points at 2 minute resolution "
            "plus min, max, first and last. Use it to find when a metric changed."
        ),
        args_model=QueryMetricsArgs,
    ),
    "list_recent_changes": ToolSpec(
        description=(
            "List recent deploys, config pushes, secret rotations and artifact publishes, oldest first. "
            "Omit service to see every service."
        ),
        args_model=ListRecentChangesArgs,
    ),
    "search_logs": ToolSpec(
        description=(
            "Search a service's logs. Returns the most recent matching lines (oldest first), the total match "
            "count and a count per level. Every word in query must appear in the line."
        ),
        args_model=SearchLogsArgs,
    ),
    "get_k8s_state": ToolSpec(
        description=(
            "Describe a Kubernetes workload or node: spec, resource limits, autoscaler status, node conditions "
            "and pods with status, restarts and last state."
        ),
        args_model=GetK8sStateArgs,
    ),
    "get_k8s_events": ToolSpec(
        description="List recent Kubernetes events, oldest first. Omit target to see cluster wide events.",
        args_model=GetK8sEventsArgs,
    ),
}

METRICS_TOOLS = ["query_metrics", "list_recent_changes"]
LOGS_TOOLS = ["search_logs", "get_k8s_state", "get_k8s_events"]


def run_tool(sim: Simulator, name: str, raw_args: dict[str, Any] | None) -> dict[str, Any]:
    """Run one tool against the simulator.

    Unknown tools and bad arguments return an {"error": ...} object instead of
    raising, so the model can read the error and correct itself.
    """
    spec = TOOL_SPECS.get(name)
    if spec is None:
        return {"error": f'unknown tool "{name}"'}
    try:
        args = spec.args_model.model_validate(raw_args or {})
    except ValidationError as exc:
        problems = "; ".join(f"{'.'.join(str(p) for p in e['loc'])} {e['msg']}" for e in exc.errors())
        return {"error": f"invalid arguments: {problems}"}
    method: Callable[..., dict[str, Any]] = getattr(sim, name)
    return method(**args.model_dump())


def build_tools(sim: Simulator, names: list[str]) -> list[BaseTool]:
    """LangChain tool objects, used to tell a chat model which tools exist."""
    tools: list[BaseTool] = []
    for name in names:
        spec = TOOL_SPECS[name]

        def call(tool_name: str = name, **kwargs: Any) -> dict[str, Any]:
            return run_tool(sim, tool_name, kwargs)

        tools.append(
            StructuredTool.from_function(
                func=call, name=name, description=spec.description, args_schema=spec.args_model
            )
        )
    return tools

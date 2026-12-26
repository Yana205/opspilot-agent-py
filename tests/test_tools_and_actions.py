"""Tool definitions, the remediation allowlist and the executor."""

from __future__ import annotations

import pytest

from opspilot.actions import ALLOWED_ACTIONS, ActionRejectedError, describe_action, validate_action
from opspilot.executor import NotApprovedError, execute_plan
from opspilot.schemas import Approval, RemediationAction
from opspilot.sim import Simulator, get_scenario
from opspilot.tools import LOGS_TOOLS, METRICS_TOOLS, TOOL_SPECS, build_tools, run_tool

CHECKOUT = get_scenario("checkout-latency")
APPROVED = Approval(decision="approve")


def test_tool_names_match_the_typescript_project() -> None:
    assert set(TOOL_SPECS) == {
        "query_metrics",
        "list_recent_changes",
        "search_logs",
        "get_k8s_state",
        "get_k8s_events",
    }
    assert set(METRICS_TOOLS + LOGS_TOOLS) == set(TOOL_SPECS)


def test_run_tool_returns_errors_as_data() -> None:
    sim = Simulator(CHECKOUT)
    assert run_tool(sim, "drop_database", {}) == {"error": 'unknown tool "drop_database"'}
    assert "invalid arguments: service" in run_tool(sim, "query_metrics", {"metric": "x"})["error"]
    assert "invalid arguments" in run_tool(sim, "query_metrics", None)["error"]


def test_run_tool_calls_the_simulator() -> None:
    result = run_tool(Simulator(CHECKOUT), "get_k8s_state", {"target": "checkout-api"})
    assert result["hpa"]["max_replicas"] == 4


def test_langchain_tools_carry_name_description_and_schema() -> None:
    tools = build_tools(Simulator(CHECKOUT), LOGS_TOOLS)
    assert [tool.name for tool in tools] == LOGS_TOOLS
    assert all(tool.description for tool in tools)
    events = tools[2].invoke({"target": "checkout-api"})
    assert events["events"][0]["reason"] == "SuccessfulRescale"


def test_there_is_no_destructive_action_on_the_allowlist() -> None:
    assert sorted(ALLOWED_ACTIONS) == [
        "prune_logs",
        "restart_workload",
        "rollback_deploy",
        "scale_workload",
        "set_log_level",
        "set_memory_limit",
    ]


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        ({"action": "delete_volume", "target": "inventory-db"}, "not on the allowlist"),
        ({"action": "scale_workload", "target": "checkout-api", "replicas": 0}, "between 1 and 20"),
        ({"action": "scale_workload", "target": "checkout-api", "replicas": 500}, "between 1 and 20"),
        ({"action": "scale_workload", "target": "checkout-api"}, "between 1 and 20"),
        ({"action": "scale_workload", "target": "billing", "replicas": 3}, "unknown target"),
        ({"action": "restart_workload", "target": "inventory-db"}, "must be a deployment"),
        ({"action": "prune_logs", "target": "checkout-api"}, "must be a node"),
        ({"action": "rollback_deploy", "target": "checkout-api", "to_version": "v1.0.0"}, "not a previous version"),
        ({"action": "set_memory_limit", "target": "checkout-api", "memory_limit": "64Gi"}, "between 64Mi and 8Gi"),
        ({"action": "set_memory_limit", "target": "checkout-api", "memory_limit": "plenty"}, "must look like"),
        ({"action": "set_log_level", "target": "checkout-api", "log_level": "chatty"}, "must be one of"),
        ({"target": "checkout-api"}, "not a valid action object"),
    ],
)
def test_allowlist_rejects(action: dict[str, object], reason: str) -> None:
    with pytest.raises(ActionRejectedError, match=reason):
        validate_action(CHECKOUT, action)


def test_allowlist_accepts_and_cleans_a_valid_action() -> None:
    raw = {"action": "scale_workload", "target": "checkout-api", "replicas": 10, "memory_limit": "9Gi", "reason": "x"}
    action = validate_action(CHECKOUT, raw)
    assert action.replicas == 10
    assert action.memory_limit is None  # parameters of other action types are dropped
    assert describe_action(action) == "Scale checkout-api to 10 replicas"


def test_executor_refuses_without_approval() -> None:
    scale = RemediationAction(action="scale_workload", target="checkout-api", replicas=10)
    with pytest.raises(NotApprovedError):
        execute_plan(CHECKOUT, [scale], None)
    with pytest.raises(NotApprovedError):
        execute_plan(CHECKOUT, [scale], Approval(decision="reject"))


def test_executor_revalidates_even_when_approved() -> None:
    good = RemediationAction(action="scale_workload", target="checkout-api", replicas=10)
    bad = RemediationAction(action="scale_workload", target="checkout-api", replicas=0)
    results = execute_plan(CHECKOUT, [good, bad], APPROVED)
    assert [r.ok for r in results] == [True, False]
    assert "between 1 and 20" in (results[1].error or "")

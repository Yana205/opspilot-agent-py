"""Routing: supervisor guards, conditional edges, parallel fan out and bounded loops."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langgraph.graph import END

from opspilot.graph import nodes
from opspilot.graph.common import cited_ids
from opspilot.graph.state import RunState
from opspilot.runner import Engine
from opspilot.schemas import RouteDecision


def decision(next_step: str, investigators: list[str] | None = None) -> RouteDecision:
    return RouteDecision(
        next=next_step,
        investigators=investigators or [],
        focus="f",
        hypothesis="h",
        confidence=0.5,
        reasoning="r",
    )


# -- guards (pure functions) ---------------------------------------------------


def test_first_round_is_mandatory() -> None:
    guarded = nodes.apply_route_guards(decision("remediate"), rounds_used=0, max_rounds=2)
    assert guarded.next == "investigate"
    assert guarded.investigators == ["metrics", "logs"]
    assert guarded.overridden


def test_investigation_budget_is_enforced() -> None:
    guarded = nodes.apply_route_guards(decision("investigate", ["logs"]), rounds_used=2, max_rounds=2)
    assert guarded.next == "remediate"
    assert guarded.investigators == []
    assert "budget" in (guarded.overridden or "")


def test_valid_decisions_pass_through() -> None:
    guarded = nodes.apply_route_guards(decision("investigate", ["logs", "logs"]), rounds_used=1, max_rounds=2)
    assert (guarded.next, guarded.investigators, guarded.overridden) == ("investigate", ["logs"], None)
    assert nodes.apply_route_guards(decision("investigate"), 1, 2).investigators == ["metrics", "logs"]
    assert nodes.apply_route_guards(decision("remediate", ["logs"]), 1, 2).investigators == []


# -- conditional edges ---------------------------------------------------------


def test_route_after_supervisor() -> None:
    def state(route: RouteDecision) -> RunState:
        return RunState(routes=[route.model_dump()])

    both = nodes.route_after_supervisor(state(decision("investigate", ["metrics", "logs"])))
    assert both == ["metrics_investigator", "logs_investigator"]  # a list means parallel fan out
    assert nodes.route_after_supervisor(state(decision("investigate", ["logs"]))) == ["logs_investigator"]
    assert nodes.route_after_supervisor(state(decision("remediate"))) == "runbook"
    assert nodes.route_after_supervisor(state(decision("close"))) == "reporter"


def test_route_after_planner_and_approval() -> None:
    assert nodes.route_after_planner(RunState(plan={"actions": [{"action": "x"}]})) == "approval"
    assert nodes.route_after_planner(RunState(plan={"actions": []})) == "reporter"
    assert nodes.route_after_approval(RunState(approval={"decision": "approve"})) == "execute"
    assert nodes.route_after_approval(RunState(approval={"decision": "reject"})) == "reporter"
    assert nodes.route_after_approval(RunState()) == "reporter"


def test_route_after_review_retries_once() -> None:
    rejected = {"approved": False}
    assert nodes.route_after_review(RunState(review=rejected, report_attempts=1)) == "reporter"
    assert nodes.route_after_review(RunState(review=rejected, report_attempts=2)) == END
    assert nodes.route_after_review(RunState(review={"approved": True}, report_attempts=1)) == END


# -- the compiled graph ----------------------------------------------------------


def node_order(events: list[dict[str, Any]]) -> list[str]:
    return [event["node"] for event in events if event["type"] == "node_start"]


def test_happy_path_visits_every_stage_in_order(engine: Engine) -> None:
    result = engine.run_to_completion("checkout-latency")
    order = node_order(result.events)
    assert order[:2] == ["triage", "supervisor"]
    assert set(order[2:4]) == {"metrics_investigator", "logs_investigator"}  # same step, either order
    assert order[4:] == [
        "supervisor",
        "runbook",
        "planner",
        "approval",  # runs until the interrupt
        "approval",  # runs again on resume
        "execute",
        "verify",
        "reporter",
        "reviewer",
    ]
    assert result.outcome == "resolved"


def test_supervisor_can_send_one_investigator_back_for_a_second_round(engine: Engine) -> None:
    result = engine.run_to_completion("crashloop")
    assert node_order(result.events).count("metrics_investigator") == 2
    assert node_order(result.events).count("logs_investigator") == 1
    assert [route["next"] for route in result.state["routes"]] == ["investigate", "investigate", "remediate"]
    assert result.state["rounds"] == 2


def test_evidence_ids_are_unique_and_numbered_per_investigator(engine: Engine) -> None:
    result = engine.run_to_completion("crashloop")
    ids = [item["id"] for item in result.state["evidence"]]
    assert len(ids) == len(set(ids))
    assert sorted(i for i in ids if i.startswith("M")) == ["M1", "M2", "M3", "M4", "M5"]
    assert sorted(i for i in ids if i.startswith("L")) == ["L1", "L2", "L3"]
    assert [i for i in ids if i[0] in "XV"] == ["X1", "V1"]


def test_supervisor_loop_is_bounded_when_the_model_never_stops(scripted_engine: Callable[..., Engine]) -> None:
    always = {
        "next": "investigate",
        "investigators": ["metrics", "logs"],
        "focus": "look again",
        "hypothesis": "unsure",
        "confidence": 0.1,
        "reasoning": "more data",
    }
    engine = scripted_engine("checkout-latency", {"supervisor": [always]})
    result = engine.run_to_completion("checkout-latency")
    assert result.state["rounds"] == engine.settings.max_investigation_rounds == 2
    assert result.state["routes"][-1]["next"] == "remediate"
    assert "budget" in result.state["routes"][-1]["overridden"]
    assert result.outcome == "resolved"


def test_investigator_tool_budget_is_enforced(scripted_engine: Callable[..., Engine]) -> None:
    engine = scripted_engine("checkout-latency", {}, max_tool_calls_per_round=2)
    result = engine.run_to_completion("checkout-latency")
    per_agent: dict[str, int] = {}
    for item in result.state["evidence"]:
        per_agent[item["agent"]] = per_agent.get(item["agent"], 0) + 1
    assert per_agent["metrics_investigator"] == 2
    assert per_agent["logs_investigator"] == 2


def test_duplicate_tool_calls_reuse_the_evidence_id(scripted_engine: Callable[..., Engine]) -> None:
    call = {"tool": "get_k8s_state", "args": {"target": "checkout-api"}}
    script = {"logs_investigator": [{"turns": [[call], [call]], "summary": "Saturated [L1]."}]}
    result = scripted_engine("checkout-latency", script).run_to_completion("checkout-latency")
    assert [e["id"] for e in result.state["evidence"] if e["agent"] == "logs_investigator"] == ["L1"]
    duplicates = [
        e["duplicate"] for e in result.events if e["type"] == "tool_result" and e["node"] == "logs_investigator"
    ]
    assert duplicates == [False, True]


def test_cited_ids_reads_single_and_grouped_citations() -> None:
    assert cited_ids("CPU rose [M1][L2], then [M1, X1; V1] and [not an id] [Q7]") == ["M1", "L2", "X1", "V1"]
    assert cited_ids("no citations here") == []


def test_report_review_loop_runs_once_then_passes(engine: Engine) -> None:
    result = engine.run_to_completion("deploy-5xx")  # its first scripted draft cites evidence that does not exist
    reviews = [event["review"] for event in result.events if event["type"] == "review"]
    assert [review["approved"] for review in reviews] == [False, True]
    assert "[M9]" in reviews[0]["citation_issues"][0]
    assert result.state["report_attempts"] == 2


def test_model_call_budget_stops_a_runaway_run(scripted_engine: Callable[..., Engine]) -> None:
    result = scripted_engine("checkout-latency", {}, max_llm_calls=3).run_to_completion("checkout-latency")
    assert result.outcome == "failed"
    errors = [event["message"] for event in result.events if event["type"] == "error"]
    assert "budget" in errors[0]
    assert not result.state.get("applied_actions")


def test_invalid_structured_output_fails_the_run_safely(scripted_engine: Callable[..., Engine]) -> None:
    engine = scripted_engine("checkout-latency", {"triage": {"severity": "catastrophic"}})
    result = engine.run_to_completion("checkout-latency")
    assert result.outcome == "failed"
    assert "did not return a valid Triage" in result.events[-1]["message"]


def test_trace_has_one_span_per_node_execution(engine: Engine) -> None:
    result = engine.run_to_completion("checkout-latency")
    trace = result.state["trace"]
    assert [span["node"] for span in trace].count("supervisor") == 2
    assert sum(span["llm_calls"] for span in trace) == result.events[-1]["usage"]["llm_calls"] == 13
    assert all(span["status"] == "ok" for span in trace)

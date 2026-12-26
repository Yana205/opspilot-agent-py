"""The graph state: everything a run knows, as plain JSON-like data.

Values are dicts and lists on purpose (no message objects, no class
instances). Pydantic validates data where it is produced, then `model_dump()`
stores it. That keeps checkpoints small and portable: a paused run can be
written to SQLite and resumed by another process.

A key annotated with `operator.add` has a reducer: when a node returns a list
for it, LangGraph appends instead of overwriting. That is what lets the two
investigators run in parallel and both add evidence without a conflict.
Keys without an annotation are simply replaced by the latest write.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

Json = dict[str, Any]


class RunState(TypedDict, total=False):
    run_id: str
    scenario_id: str

    triage: Json  # schemas.Triage
    routes: Annotated[list[Json], operator.add]  # schemas.RouteDecision, one per supervisor turn
    rounds: int  # investigation rounds started so far
    findings: Annotated[list[Json], operator.add]  # schemas.Finding
    evidence: Annotated[list[Json], operator.add]  # schemas.Evidence
    security_flags: Annotated[list[Json], operator.add]  # schemas.SecurityFlag

    runbook: Json  # schemas.RunbookMatch
    plan: Json  # schemas.PlanState
    approval: Json  # schemas.Approval
    # Actions executed against the simulator. Only the execute node writes here.
    applied_actions: Annotated[list[Json], operator.add]  # schemas.RemediationAction
    verification: Json  # schemas.Verification

    report: Json  # schemas.Report
    report_markdown: str
    report_attempts: int
    review: Json  # schemas.ReviewState

    # One entry per node execution: duration, model calls, tokens, cost, tool calls.
    trace: Annotated[list[Json], operator.add]  # schemas.NodeSpan


def usage_totals(state: RunState) -> dict[str, float]:
    """Sum the per node trace into run totals."""
    totals: dict[str, float] = {
        "llm_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "tool_calls": 0,
    }
    for span in state.get("trace", []):
        for key in totals:
            totals[key] += span.get(key, 0)
    totals["cost_usd"] = round(totals["cost_usd"], 6)
    return totals

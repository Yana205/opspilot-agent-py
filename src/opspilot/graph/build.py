"""Wires the nodes into a LangGraph StateGraph.

START -> triage -> supervisor -+-> metrics_investigator -+
                     ^         +-> logs_investigator ----+   (fan out, fan in, bounded rounds)
                     +-----------------------------------+
         supervisor -> runbook -> planner -> approval (interrupt) -> execute -> verify
         verify / rejected approval / empty plan / close -> reporter <-> reviewer -> END
"""

from __future__ import annotations

import sqlite3
from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from opspilot.config import Settings
from opspilot.graph import nodes
from opspilot.graph.common import Deps, node
from opspilot.graph.state import RunState

IncidentGraph = CompiledStateGraph[RunState, None, RunState, RunState]


def make_checkpointer(settings: Settings) -> BaseCheckpointSaver[Any]:
    """In memory by default. CHECKPOINTER=sqlite keeps paused runs across a restart."""
    if settings.checkpointer == "sqlite":
        # One connection shared by the worker threads; SqliteSaver serialises access with a lock.
        connection = sqlite3.connect(settings.sqlite_path, check_same_thread=False)
        saver = SqliteSaver(connection)
        saver.setup()
        return saver
    return InMemorySaver()


def build_graph(deps: Deps, checkpointer: BaseCheckpointSaver[Any] | None = None) -> IncidentGraph:
    graph = StateGraph(RunState)

    graph.add_node("triage", node("triage", nodes.triage, deps))
    graph.add_node("supervisor", node("supervisor", nodes.supervisor, deps))
    graph.add_node("metrics_investigator", node("metrics_investigator", nodes.investigator, deps))
    graph.add_node("logs_investigator", node("logs_investigator", nodes.investigator, deps))
    graph.add_node("runbook", node("runbook", nodes.runbook, deps))
    graph.add_node("planner", node("planner", nodes.planner, deps))
    graph.add_node("approval", node("approval", nodes.approval, deps))
    graph.add_node("execute", node("execute", nodes.execute, deps))
    graph.add_node("verify", node("verify", nodes.verify, deps))
    graph.add_node("reporter", node("reporter", nodes.reporter, deps))
    graph.add_node("reviewer", node("reviewer", nodes.reviewer, deps))

    graph.add_edge(START, "triage")
    graph.add_edge("triage", "supervisor")
    graph.add_conditional_edges(
        "supervisor",
        nodes.route_after_supervisor,
        ["metrics_investigator", "logs_investigator", "runbook", "reporter"],
    )
    # Both investigators report back to the supervisor (fan in).
    graph.add_edge("metrics_investigator", "supervisor")
    graph.add_edge("logs_investigator", "supervisor")
    graph.add_edge("runbook", "planner")
    graph.add_conditional_edges("planner", nodes.route_after_planner, ["approval", "reporter"])
    graph.add_conditional_edges("approval", nodes.route_after_approval, ["execute", "reporter"])
    graph.add_edge("execute", "verify")
    graph.add_edge("verify", "reporter")
    graph.add_edge("reporter", "reviewer")
    graph.add_conditional_edges(
        "reviewer",
        partial(nodes.route_after_review, max_attempts=deps.settings.max_report_attempts),
        ["reporter", END],
    )

    return graph.compile(checkpointer=checkpointer or InMemorySaver())

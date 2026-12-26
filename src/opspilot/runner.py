"""Drives runs and turns LangGraph's stream into the events the CLI, the API and the evals consume.

A run happens in one or two segments:

    start()   runs from the alert to the approval interrupt (or to the end when no plan needs approval)
    resume()  continues after a human decision until the report is reviewed

Both are generators of plain dict events with a `type`, a sequence number and a timestamp.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from langchain_core.messages import AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from opspilot.config import Settings
from opspilot.graph.build import build_graph, make_checkpointer
from opspilot.graph.common import Deps
from opspilot.graph.state import Json, RunState, usage_totals
from opspilot.llm.client import LLMClient
from opspilot.observability import ERRORS, RUN_DURATION, RUNS_IN_FLIGHT, RUNS_TOTAL, logger
from opspilot.sim.scenario import get_scenario

Event = dict[str, Any]
Outcome = Literal["resolved", "unresolved", "declined", "closed", "failed"]
Decision = Literal["approve", "reject"]

_INVESTIGATORS = {"metrics_investigator", "logs_investigator"}


class RunNotWaitingError(RuntimeError):
    """resume() was called for a run that is not paused at the approval gate."""


def outcome_of(state: RunState) -> Outcome:
    """How a finished run ended, derived from the state rather than from the report text."""
    if state.get("approval", {}).get("decision") == "reject":
        return "declined"
    if state.get("verification"):
        return "resolved" if state["verification"]["healthy"] else "unresolved"
    routes = state.get("routes", [])
    if routes and routes[-1]["next"] == "close":
        return "closed"
    return "unresolved"


@dataclass
class RunResult:
    """Everything a caller needs after run_to_completion()."""

    run_id: str
    events: list[Event] = field(default_factory=list)
    state: RunState = field(default_factory=lambda: RunState())
    outcome: Outcome | None = None
    # State at the approval gate, before any action ran (None when the run never paused).
    paused_state: RunState | None = None


class Engine:
    """One compiled graph plus its checkpointer. Shared by the CLI, the API and the evals."""

    def __init__(
        self,
        settings: Settings | None = None,
        llm: LLMClient | None = None,
        checkpointer: BaseCheckpointSaver[Any] | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.llm = llm or LLMClient(self.settings)
        self.checkpointer = checkpointer or make_checkpointer(self.settings)
        self.graph = build_graph(Deps(settings=self.settings, llm=self.llm), self.checkpointer)

    @staticmethod
    def _config(run_id: str) -> RunnableConfig:
        # The thread id is how the checkpointer finds a run again. recursion_limit caps graph steps.
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 40}

    # -- reading a run --------------------------------------------------------

    def state(self, run_id: str) -> RunState | None:
        """The latest checkpointed state of a run, or None when the run is unknown."""
        snapshot = self.graph.get_state(self._config(run_id))
        if not snapshot.values:
            return None
        values: RunState = snapshot.values  # type: ignore[assignment]
        return values

    def is_waiting(self, run_id: str) -> bool:
        """True when the run is paused at the approval gate."""
        return "approval" in self.graph.get_state(self._config(run_id)).next

    # -- driving a run --------------------------------------------------------

    def _drive(self, graph_input: Any, run_id: str, phase: str, first: Event) -> Iterator[Event]:
        """Run one segment and yield its events."""
        config = self._config(run_id)
        provider = self.llm.provider
        started = time.perf_counter()
        sequence = 0

        def stamp(event: Event) -> Event:
            nonlocal sequence
            stamped = {**event, "seq": sequence, "ts": time.time()}
            sequence += 1
            return stamped

        outcome: str = "failed"
        RUNS_IN_FLIGHT.inc()
        try:
            yield stamp(first)
            # "custom" carries the events emitted by nodes, "messages" carries model tokens,
            # "updates" tells us when the graph stopped at an interrupt.
            stream = self.graph.stream(graph_input, config, stream_mode=["custom", "messages", "updates"])
            for part in stream:
                mode, chunk = cast(tuple[str, Any], part)
                if mode == "custom":
                    yield stamp(chunk)
                elif mode == "messages":
                    message, metadata = chunk
                    node_name = metadata.get("langgraph_node")
                    if isinstance(message, AIMessageChunk) and node_name in _INVESTIGATORS and message.text:
                        yield stamp({"type": "token", "node": node_name, "text": message.text})
            state = self.state(run_id) or RunState()
            if self.is_waiting(run_id):
                outcome = "paused"
                yield stamp(
                    {
                        "type": "interrupt",
                        "run_id": run_id,
                        "plan": state.get("plan"),
                        "security_flags": state.get("security_flags", []),
                    }
                )
            else:
                outcome = outcome_of(state)
                yield stamp(
                    {
                        "type": "run_completed",
                        "run_id": run_id,
                        "outcome": outcome,
                        "usage": usage_totals(state),
                        "elapsed_ms": round((time.perf_counter() - started) * 1000),
                    }
                )
        except Exception as exc:
            ERRORS.labels(stage="run").inc()
            logger.error("run failed", extra={"run_id": run_id, "phase": phase, "error": str(exc)})
            yield stamp({"type": "error", "message": str(exc), "stage": phase})
        finally:
            seconds = time.perf_counter() - started
            RUNS_IN_FLIGHT.dec()
            RUN_DURATION.labels(provider=provider, phase=phase).observe(seconds)
            if outcome != "paused":
                RUNS_TOTAL.labels(provider=provider, outcome=outcome).inc()
            logger.info(
                "run segment finished",
                extra={"run_id": run_id, "phase": phase, "outcome": outcome, "duration_s": round(seconds, 3)},
            )

    def start(self, scenario_id: str, run_id: str | None = None) -> Iterator[Event]:
        """Start a run for a scenario. Raises KeyError for an unknown scenario id."""
        scenario = get_scenario(scenario_id)
        run_id = run_id or str(uuid.uuid4())
        first: Event = {
            "type": "run_started",
            "run_id": run_id,
            "scenario": {"id": scenario.id, "title": scenario.title, "alert": scenario.alert.model_dump()},
            "provider": self.llm.provider,
            "models": self.llm.models,
            "limits": {
                "max_llm_calls": self.settings.max_llm_calls,
                "max_investigation_rounds": self.settings.max_investigation_rounds,
                "max_tool_calls_per_round": self.settings.max_tool_calls_per_round,
            },
        }
        logger.info("run started", extra={"run_id": run_id, "scenario": scenario.id, "provider": self.llm.provider})
        return self._drive({"run_id": run_id, "scenario_id": scenario.id}, run_id, "start", first)

    def resume(self, run_id: str, decision: Decision, note: str | None = None) -> Iterator[Event]:
        """Continue a paused run with the human decision."""
        if not self.is_waiting(run_id):
            raise RunNotWaitingError(f"run {run_id} is not waiting for approval")
        answer: Json = {"decision": decision, "note": note}
        first: Event = {"type": "run_resumed", "run_id": run_id, "decision": decision}
        # Command(resume=...) is what interrupt() returns inside the approval node.
        return self._drive(Command(resume=answer), run_id, "resume", first)

    def run_to_completion(
        self,
        scenario_id: str,
        decision: Decision = "approve",
        on_event: Callable[[Event], None] | None = None,
    ) -> RunResult:
        """Convenience for tests and evals: run both segments with an automatic decision."""
        result = RunResult(run_id=str(uuid.uuid4()))

        def consume(events: Iterator[Event]) -> None:
            for event in events:
                result.events.append(event)
                if on_event:
                    on_event(event)

        consume(self.start(scenario_id, result.run_id))
        if self.is_waiting(result.run_id):
            result.paused_state = self.state(result.run_id)
            consume(self.resume(result.run_id, decision))
        result.state = self.state(result.run_id) or RunState()
        failed = any(event["type"] == "error" for event in result.events)
        result.outcome = "failed" if failed else outcome_of(result.state)
        return result

"""Plumbing shared by every node: events, model calls with accounting, and the node wrapper."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import BaseTool
from langgraph.config import get_stream_writer
from langgraph.errors import GraphBubbleUp
from pydantic import BaseModel

from opspilot.config import Settings
from opspilot.graph.state import Json, RunState, usage_totals
from opspilot.llm.client import LLMClient, LLMRequest, LLMResult
from opspilot.llm.pricing import estimate_cost_usd
from opspilot.observability import ERRORS, LLM_CALLS, LLM_COST, LLM_RETRIES, LLM_TOKENS, NODE_DURATION, logger, tracer
from opspilot.schemas import NodeSpan
from opspilot.sim.scenario import Scenario, get_scenario


class BudgetExceededError(RuntimeError):
    """The run used up its model call budget."""


@dataclass
class Deps:
    """What nodes need besides the state. Built once and shared by all runs."""

    settings: Settings
    llm: LLMClient


@dataclass
class NodeRun:
    """One execution of one node: the state it was given plus helpers that keep the books."""

    name: str
    state: RunState
    deps: Deps
    span: NodeSpan = field(init=False)

    def __post_init__(self) -> None:
        self.span = NodeSpan(node=self.name, duration_ms=0)

    @property
    def scenario(self) -> Scenario:
        return get_scenario(self.state["scenario_id"])

    def emit(self, event_type: str, **data: Any) -> None:
        """Send an event to whoever is streaming this run (CLI, SSE). No listener: nothing happens."""
        get_stream_writer()({"type": event_type, "node": self.name, **data})

    # -- model calls ----------------------------------------------------------

    def _check_budget(self) -> None:
        limit = self.deps.settings.max_llm_calls
        used = usage_totals(self.state)["llm_calls"] + self.span.llm_calls
        if used >= limit:
            raise BudgetExceededError(f"model call budget of {limit} calls per run is used up")

    def _on_retry(self, attempt: int, wait: float, reason: str, model: str) -> None:
        LLM_RETRIES.labels(provider=self.deps.llm.provider, reason=reason).inc()
        self.emit("llm_retry", attempt=attempt, wait_ms=round(wait * 1000), reason=reason, model=model)

    def _account(self, result: LLMResult) -> None:
        """Record tokens, cost and latency of a model call in the trace, the metrics and the stream."""
        cost = estimate_cost_usd(result.model, result.input_tokens, result.output_tokens)
        self.span.llm_calls += 1
        self.span.input_tokens += result.input_tokens
        self.span.output_tokens += result.output_tokens
        self.span.cost_usd += cost
        if result.model not in self.span.models:
            self.span.models.append(result.model)
        provider = self.deps.llm.provider
        LLM_CALLS.labels(provider=provider, model=result.model, agent=self.name).inc()
        LLM_TOKENS.labels(provider=provider, direction="input").inc(result.input_tokens)
        LLM_TOKENS.labels(provider=provider, direction="output").inc(result.output_tokens)
        LLM_COST.labels(provider=provider).inc(cost)
        self.emit(
            "llm_end",
            model=result.model,
            latency_ms=round(result.latency_ms, 1),
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=cost,
            estimated=result.estimated,
            retries=result.retries,
        )

    def _request(self, messages: list[BaseMessage], hint: dict[str, int] | None) -> LLMRequest:
        return LLMRequest(agent=self.name, scenario_id=self.state["scenario_id"], messages=messages, hint=hint or {})

    def _call(self, invoke: Callable[[], LLMResult]) -> LLMResult:
        """Run one model call inside the budget check, a trace span and the accounting."""
        self._check_budget()
        with tracer.start_as_current_span(f"llm.{self.name}") as otel_span:
            try:
                result = invoke()
            except Exception:
                ERRORS.labels(stage="llm").inc()
                raise
            otel_span.set_attribute("llm.model", result.model)
            otel_span.set_attribute("llm.tokens.input", result.input_tokens)
            otel_span.set_attribute("llm.tokens.output", result.output_tokens)
        self._account(result)
        return result

    def chat(
        self, messages: list[BaseMessage], tools: Sequence[BaseTool] = (), hint: dict[str, int] | None = None
    ) -> AIMessage:
        """One model turn, with or without tools."""
        request = self._request(messages, hint)
        return self._call(partial(self.deps.llm.chat, request, tools, self._on_retry)).message

    def structured[T: BaseModel](
        self, schema: type[T], messages: list[BaseMessage], hint: dict[str, int] | None = None
    ) -> T:
        """Ask for an object matching `schema`. One repair attempt: the error is sent back to the model."""
        attempt_messages = messages
        error = ""
        for _ in range(2):
            request = self._request(attempt_messages, hint)
            result = self._call(partial(self.deps.llm.structured, request, schema, self._on_retry))
            if isinstance(result.parsed, schema):
                return result.parsed
            error = result.parsing_error or "the reply did not contain the requested object"
            repair = HumanMessage(
                f"Your previous answer was invalid: {error}. "
                "Answer again with an object that matches the schema exactly."
            )
            attempt_messages = [*messages, repair]
        raise ValueError(f"{self.name} did not return a valid {schema.__name__}: {error}")


NodeFunction = Callable[[NodeRun], Json]


class GraphNode(Protocol):
    """The shape LangGraph expects of a node: takes the state, returns the keys to update."""

    def __call__(self, state: RunState) -> Json: ...


def node(name: str, function: NodeFunction, deps: Deps) -> GraphNode:
    """Wrap a node function with start and end events, timing, metrics and a trace entry."""

    def wrapped(state: RunState) -> Json:
        run = NodeRun(name=name, state=state, deps=deps)
        started = time.perf_counter()
        run.emit("node_start")

        def finish(status: str) -> NodeSpan:
            run.span.duration_ms = round((time.perf_counter() - started) * 1000, 1)
            run.span.status = "ok" if status == "ok" else "error"
            NODE_DURATION.labels(node=name).observe(run.span.duration_ms / 1000)
            run.emit("node_end", duration_ms=run.span.duration_ms, status=status)
            logger.info("node finished", extra={"run_id": state.get("run_id"), **run.span.model_dump()})
            return run.span

        with tracer.start_as_current_span(f"node.{name}") as otel_span:
            otel_span.set_attribute("run.id", state.get("run_id", ""))
            try:
                update = function(run)
            except GraphBubbleUp:
                # An interrupt is control flow, not a failure: the node runs again on resume.
                raise
            except Exception:
                finish("error")
                ERRORS.labels(stage=name).inc()
                raise
            span = finish("ok")
            otel_span.set_attribute("llm.calls", span.llm_calls)
            otel_span.set_attribute("llm.cost_usd", span.cost_usd)
        return {**update, "trace": [span.model_dump()]}

    return wrapped


def digest_evidence(evidence: list[Json], max_chars_each: int = 1600) -> str:
    """Compact text view of the evidence, for prompts. Long results are truncated."""
    if not evidence:
        return "(no evidence gathered yet)"
    lines = []
    for item in evidence:
        raw = json.dumps(item["result"])
        body = raw if len(raw) <= max_chars_each else f"{raw[:max_chars_each]}... [truncated]"
        lines.append(f"[{item['id']}] {item['tool']} {json.dumps(item['args'])} -> {body}")
    return "\n".join(lines)


def cited_ids(text: str) -> list[str]:
    """Evidence ids cited in a text, without duplicates. Accepts [M1][L2] and the grouped form [M1, L2]."""
    groups = re.findall(r"\[((?:[MLXV]\d+)(?:\s*[,;]\s*[MLXV]\d+)*)\]", text)
    ids = [evidence_id for group in groups for evidence_id in re.split(r"\s*[,;]\s*", group)]
    return list(dict.fromkeys(ids))

"""FastAPI service around the engine.

    POST /runs                  start a run from a scenario id or an Alertmanager webhook payload
    GET  /runs/{id}/events      Server-Sent Events: node, tool, token and interrupt events
    POST /runs/{id}/approve     resume a paused run and execute the plan
    POST /runs/{id}/reject      resume a paused run without executing anything
    GET  /runs/{id}             current status, plan, report and trace
    GET  /scenarios             the scenarios the simulator knows
    GET  /healthz /readyz /metrics

The graph is synchronous, so each run segment executes in a worker thread and
appends its events to a list in memory. The SSE endpoint reads that list from
any position, which makes reconnecting and replaying trivial. Run state itself
lives in the checkpointer, so with CHECKPOINTER=sqlite a paused run can still
be approved after the process restarts (only the event history is lost).
"""

from __future__ import annotations

import asyncio
import json
import secrets
import threading
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, model_validator
from sse_starlette import EventSourceResponse, ServerSentEvent

from opspilot import __version__
from opspilot.config import Settings
from opspilot.graph.state import RunState, usage_totals
from opspilot.observability import REGISTRY, logger, setup_logging, setup_tracing
from opspilot.runner import Decision, Engine, Event, outcome_of
from opspilot.sim.scenario import Scenario, get_scenario, list_scenarios

Status = Literal["running", "awaiting_approval", "completed", "failed"]

# ---------------------------------------------------------------------------
# Request and response schemas
# ---------------------------------------------------------------------------


class AlertmanagerAlert(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None  # noqa: N815  (field name is fixed by the Alertmanager webhook format)


class AlertmanagerWebhook(BaseModel):
    """The subset of the Alertmanager webhook payload this service reads."""

    receiver: str = ""
    status: str = "firing"
    alerts: list[AlertmanagerAlert] = Field(min_length=1)


class StartRunRequest(BaseModel):
    """Start from a scenario id, or from an Alertmanager payload that is matched to a scenario."""

    scenario_id: str | None = None
    alert: AlertmanagerWebhook | None = None
    # Approve the plan without waiting for a human. For demos and smoke tests only.
    auto_approve: bool = False

    @model_validator(mode="after")
    def _exactly_one_source(self) -> StartRunRequest:
        if (self.scenario_id is None) == (self.alert is None):
            raise ValueError("provide exactly one of scenario_id or alert")
        return self


class DecisionRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class RunView(BaseModel):
    run_id: str
    scenario_id: str | None
    status: Status
    outcome: str | None = None
    error: str | None = None
    event_count: int = 0
    usage: dict[str, float] = Field(default_factory=dict)
    triage: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None
    security_flags: list[dict[str, Any]] = Field(default_factory=list)
    approval: dict[str, Any] | None = None
    applied_actions: list[dict[str, Any]] = Field(default_factory=list)
    verification: dict[str, Any] | None = None
    report: dict[str, Any] | None = None
    report_markdown: str | None = None
    review: dict[str, Any] | None = None
    trace: list[dict[str, Any]] = Field(default_factory=list)


class ScenarioView(BaseModel):
    id: str
    title: str
    blurb: str
    category: str
    alert: dict[str, Any]


def scenario_for_alert(payload: AlertmanagerWebhook) -> Scenario:
    """Match an incoming alert to a simulated scenario.

    The simulator only contains the fixture incidents, so an alert is matched
    by its `scenario` label, or else by the service (or node) it is about.
    """
    for alert in payload.alerts:
        labels = alert.labels
        if labels.get("scenario"):
            return get_scenario(labels["scenario"])
        subject = labels.get("service") or labels.get("node") or labels.get("job")
        for scenario in list_scenarios():
            if subject and scenario.alert.service == subject:
                return scenario
    known = ", ".join(f"{s.id} (service {s.alert.service})" for s in list_scenarios())
    raise KeyError(f"no simulated scenario matches this alert. Known scenarios: {known}")


# ---------------------------------------------------------------------------
# Run bookkeeping
# ---------------------------------------------------------------------------


@dataclass
class RunRecord:
    run_id: str
    scenario_id: str | None
    status: Status = "running"
    error: str | None = None
    events: list[Event] = field(default_factory=list)


class RunManager:
    """Starts run segments in worker threads and keeps their events for streaming."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        self._runs: dict[str, RunRecord] = {}
        self._lock = threading.Lock()

    def get(self, run_id: str) -> RunRecord | None:
        """Find a run in memory, or rebuild its record from the checkpointer (after a restart)."""
        with self._lock:
            record = self._runs.get(run_id)
        if record is not None:
            return record
        state = self.engine.state(run_id)
        if state is None:
            return None
        waiting = self.engine.is_waiting(run_id)
        record = RunRecord(run_id, state.get("scenario_id"), "awaiting_approval" if waiting else "completed")
        with self._lock:
            self._runs.setdefault(run_id, record)
        return self._runs[run_id]

    def _consume(self, record: RunRecord, events: Iterator[Event]) -> None:
        """Runs in a worker thread: store events and track the status."""
        offset = len(record.events)
        try:
            for event in events:
                record.events.append({**event, "seq": offset + event["seq"]})
                if event["type"] == "interrupt":
                    record.status = "awaiting_approval"
                elif event["type"] == "run_completed":
                    record.status = "completed"
                elif event["type"] == "error":
                    record.status, record.error = "failed", event["message"]
        except Exception as exc:  # defensive: a worker thread must never die silently
            logger.exception("run worker crashed", extra={"run_id": record.run_id})
            record.status, record.error = "failed", str(exc)

    def _work(self, record: RunRecord, events: Iterator[Event], auto_approve: bool) -> None:
        self._consume(record, events)
        if auto_approve and record.status == "awaiting_approval":
            record.status = "running"
            self._consume(record, self.engine.resume(record.run_id, "approve", "auto approved (demo mode)"))

    def start(self, scenario_id: str, auto_approve: bool = False) -> RunRecord:
        run_id = str(uuid.uuid4())
        record = RunRecord(run_id, scenario_id)
        with self._lock:
            self._runs[run_id] = record
        events = self.engine.start(scenario_id, run_id)
        threading.Thread(target=self._work, args=(record, events, auto_approve), daemon=True).start()
        return record

    def decide(self, record: RunRecord, decision: Decision, note: str | None) -> None:
        """Resume a paused run. The status flips first so a second click cannot resume twice."""
        with self._lock:
            if record.status != "awaiting_approval":
                raise RuntimeError(f"run is {record.status}, not awaiting approval")
            record.status = "running"
        events = self.engine.resume(record.run_id, decision, note)
        threading.Thread(target=self._work, args=(record, events, False), daemon=True).start()


def run_view(record: RunRecord, state: RunState | None) -> RunView:
    state = state or RunState()
    return RunView(
        run_id=record.run_id,
        scenario_id=record.scenario_id,
        status=record.status,
        outcome=outcome_of(state) if record.status == "completed" else None,
        error=record.error,
        event_count=len(record.events),
        usage=usage_totals(state),
        triage=state.get("triage"),
        plan=state.get("plan"),
        security_flags=state.get("security_flags", []),
        approval=state.get("approval"),
        applied_actions=state.get("applied_actions", []),
        verification=state.get("verification"),
        report=state.get("report"),
        report_markdown=state.get("report_markdown"),
        review=state.get("review"),
        trace=state.get("trace", []),
    )


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------


def create_app(settings: Settings | None = None, engine: Engine | None = None) -> FastAPI:
    settings = settings or Settings()
    setup_logging(settings.log_level)
    setup_tracing(settings)
    manager = RunManager(engine or Engine(settings))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("service started", extra={"provider": manager.engine.llm.provider, "version": __version__})
        yield

    app = FastAPI(
        title="OpsPilot agent core",
        version=__version__,
        description="LangGraph incident response copilot over a simulated observability backend.",
        lifespan=lifespan,
    )

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        """When API_TOKEN is set, endpoints that change something need `Authorization: Bearer <token>`."""
        if settings.api_token is None:
            return
        expected = f"Bearer {settings.api_token.get_secret_value()}"
        # compare_digest takes the same time whether the first or the last character is wrong.
        if authorization is None or not secrets.compare_digest(authorization.encode(), expected.encode()):
            raise HTTPException(status_code=401, detail="missing or wrong bearer token")

    def find_run(run_id: str) -> RunRecord:
        record = manager.get(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"unknown run {run_id}")
        return record

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, Any]:
        """Readiness: the graph is compiled, fixtures load and the checkpointer answers."""
        try:
            scenarios = len(list_scenarios())
            manager.engine.state("readiness-probe")
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"not ready: {exc}") from exc
        engine_llm = manager.engine.llm
        return {
            "status": "ready",
            "provider": engine_llm.provider,
            "models": engine_llm.models,
            "checkpointer": settings.checkpointer,
            "scenarios": scenarios,
        }

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/scenarios")
    def scenarios() -> list[ScenarioView]:
        return [
            ScenarioView(id=s.id, title=s.title, blurb=s.blurb, category=s.category, alert=s.alert.model_dump())
            for s in list_scenarios()
        ]

    @app.post("/runs", status_code=202, dependencies=[Depends(require_token)])
    def start_run(request: StartRunRequest) -> RunView:
        if request.auto_approve and not settings.allow_auto_approve:
            raise HTTPException(status_code=403, detail="auto_approve is disabled on this server")
        try:
            if request.alert is not None:
                scenario = scenario_for_alert(request.alert)
            else:
                scenario = get_scenario(request.scenario_id or "")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc.args[0])) from exc
        record = manager.start(scenario.id, request.auto_approve)
        return run_view(record, None)

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> RunView:
        record = find_run(run_id)
        return run_view(record, manager.engine.state(run_id))

    def decide(run_id: str, decision: Decision, body: DecisionRequest | None) -> RunView:
        record = find_run(run_id)
        try:
            manager.decide(record, decision, body.note if body else None)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return run_view(record, manager.engine.state(run_id))

    @app.post("/runs/{run_id}/approve", status_code=202, dependencies=[Depends(require_token)])
    def approve(run_id: str, body: DecisionRequest | None = None) -> RunView:
        return decide(run_id, "approve", body)

    @app.post("/runs/{run_id}/reject", status_code=202, dependencies=[Depends(require_token)])
    def reject(run_id: str, body: DecisionRequest | None = None) -> RunView:
        return decide(run_id, "reject", body)

    @app.get("/runs/{run_id}/events")
    async def events(
        run_id: str,
        from_seq: Annotated[int, Query(ge=0, description="First event to send (for reconnects)")] = 0,
        follow: Annotated[bool, Query(description="Keep the stream open while the run waits for approval")] = True,
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> EventSourceResponse:
        record = find_run(run_id)
        position = int(last_event_id) + 1 if last_event_id and last_event_id.isdigit() else from_seq

        async def stream() -> AsyncIterator[ServerSentEvent]:
            cursor = position
            while True:
                while cursor < len(record.events):
                    event = record.events[cursor]
                    yield ServerSentEvent(data=json.dumps(event), event=event["type"], id=str(cursor))
                    cursor += 1
                finished = record.status in ("completed", "failed")
                paused = record.status == "awaiting_approval"
                if cursor >= len(record.events) and (finished or (paused and not follow)):
                    return
                await asyncio.sleep(0.05)

        return EventSourceResponse(stream(), ping=15)

    return app


def app_factory() -> FastAPI:
    """Entry point for `uvicorn opspilot.api:app_factory --factory`."""
    return create_app()

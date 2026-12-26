"""Pydantic models shared by the graph, the API and the evals.

Part 1 is what the language model must return (structured output).
Part 2 is records the code itself produces while a run executes.
Field names match the TypeScript OpsPilot so runs and reports can be compared.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

InvestigatorName = Literal["metrics", "logs"]

# ---------------------------------------------------------------------------
# Part 1: structured outputs of the model
# ---------------------------------------------------------------------------


class Triage(BaseModel):
    """First read of the alert, before any tool is called."""

    severity: Literal["SEV1", "SEV2", "SEV3", "SEV4"] = Field(
        description="SEV1 is a customer facing outage, SEV4 is cosmetic"
    )
    category: Literal["latency", "errors", "crash", "capacity", "data_pipeline", "other"]
    affected_service: str
    blast_radius: str = Field(description="Who and what is affected, in one or two sentences")
    customer_impact: str
    signals: list[str] = Field(description="Facts taken from the alert itself")
    initial_questions: list[str] = Field(description="What the investigation should answer first")


class Route(BaseModel):
    """The supervisor's decision about what happens next."""

    next: Literal["investigate", "remediate", "close"] = Field(
        description=(
            "investigate: gather more evidence. remediate: root cause is supported, "
            "move to runbook and plan. close: no action is needed"
        )
    )
    investigators: list[InvestigatorName] = Field(description="Which investigators to run when next is investigate")
    focus: str = Field(description="Concrete instructions for the next step")
    hypothesis: str = Field(description="Current best root cause hypothesis")
    confidence: float = Field(description="0 to 1")
    reasoning: str = Field(description="One or two sentences")


class RunbookChoice(BaseModel):
    """Which retrieved runbook applies, and its steps adapted to this incident."""

    runbook_id: str = Field(description="Id of the best matching runbook from the candidates")
    matches: bool = Field(description="False if no candidate really fits this incident")
    why: str
    steps: list[str] = Field(description="The runbook steps that apply here, adapted to this incident")
    cautions: list[str]


class RemediationAction(BaseModel):
    """One proposed change. `action` is checked against the allowlist in actions.py."""

    action: str = Field(
        description=(
            "One of: rollback_deploy, restart_workload, scale_workload, set_memory_limit, set_log_level, prune_logs"
        )
    )
    target: str = Field(description="Service or node name from the catalog")
    to_version: str | None = Field(default=None, description="rollback_deploy only")
    replicas: int | None = Field(default=None, description="scale_workload only")
    memory_limit: str | None = Field(default=None, description="set_memory_limit only, for example 3Gi")
    log_level: str | None = Field(default=None, description="set_log_level only")
    reason: str | None = None


class Plan(BaseModel):
    """The remediation plan a human is asked to approve."""

    summary: str
    actions: list[RemediationAction] = Field(
        description="One to three actions, in execution order. Empty if no allowlisted action fits"
    )
    risk: Literal["low", "medium", "high"]
    expected_effect: str = Field(description="What should change, and which metric will show it")
    rollback_plan: str
    evidence_ids: list[str] = Field(description="Evidence ids that justify this plan")


class RootCause(BaseModel):
    statement: str
    evidence_ids: list[str]


class TimelineEntry(BaseModel):
    time: str = Field(description="HH:MM")
    event: str
    evidence_ids: list[str]


class Report(BaseModel):
    """The incident report. The root cause and every timeline entry cite evidence ids."""

    title: str
    summary: str = Field(description="Two or three sentences for someone who was not on the incident")
    severity: str
    root_cause: RootCause
    timeline: list[TimelineEntry]
    actions_taken: list[str]
    resolution_status: Literal["resolved", "mitigated", "unresolved"]
    follow_ups: list[str]


class Review(BaseModel):
    """The reviewer's verdict on a report draft."""

    approved: bool
    unsupported_claims: list[str] = Field(description="Claims in the report that the cited evidence does not support")
    notes: str


# ---------------------------------------------------------------------------
# Part 2: records produced by the code
# ---------------------------------------------------------------------------


class Evidence(BaseModel):
    """One tool result with a citable id.

    M1.. come from the metrics investigator, L1.. from the logs investigator,
    X1.. are executed actions and V1 is the verification.
    """

    id: str
    agent: str
    tool: str
    args: dict[str, Any]
    result: Any


class Finding(BaseModel):
    """An investigator's written summary for one investigation round."""

    agent: Literal["metrics_investigator", "logs_investigator"]
    round: int
    summary: str
    evidence_ids: list[str]


class RouteDecision(Route):
    """A supervisor decision after the code level guards were applied."""

    round: int = 0
    # Set when a guard in code replaced the model's choice.
    overridden: str | None = None


class RunbookCandidate(BaseModel):
    id: str
    title: str
    score: float


class RunbookMatch(BaseModel):
    id: str
    title: str
    matches: bool
    why: str
    steps: list[str]
    cautions: list[str]
    candidates: list[RunbookCandidate]


class BlockedAction(BaseModel):
    """A proposed action the allowlist refused, with the reason."""

    action: dict[str, Any]
    error: str


class PlanState(Plan):
    """A plan after validation: `actions` holds only allowlisted actions."""

    blocked: list[BlockedAction] = Field(default_factory=list)


class Approval(BaseModel):
    """The human decision that resumes a paused run."""

    decision: Literal["approve", "reject"]
    note: str | None = None


class HealthCheckResult(BaseModel):
    service: str
    metric: str
    op: Literal["<", ">"]
    threshold: float
    label: str
    value: float
    passed: bool


class Verification(BaseModel):
    healthy: bool
    checks: list[HealthCheckResult]
    checked_at: str


class ReviewState(Review):
    attempt: int
    # Problems found by the deterministic citation check.
    citation_issues: list[str] = Field(default_factory=list)


class SecurityFlag(BaseModel):
    """Raised when tool output contains text that looks like instructions to an AI."""

    evidence_id: str
    tool: str
    pattern: str
    excerpt: str


class NodeSpan(BaseModel):
    """Trace record for one execution of a graph node."""

    node: str
    duration_ms: float
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    tool_calls: int = 0
    # The models that actually answered in this node (more than one after a fallback).
    models: list[str] = Field(default_factory=list)
    status: Literal["ok", "error"] = "ok"

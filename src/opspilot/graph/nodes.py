"""The graph nodes, in the order a run visits them.

Every node is a plain function: it reads the state, does one job and returns
the keys it wants to update. Functions named `route_after_*` are conditional
edges: they read the state and return the name of the next node (or nodes).
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END
from langgraph.types import interrupt

from opspilot.actions import ActionRejectedError, describe_action, validate_action
from opspilot.executor import execute_plan
from opspilot.graph.common import NodeRun, cited_ids, digest_evidence
from opspilot.graph.prompts import (
    LOGS_SYSTEM,
    METRICS_SYSTEM,
    PLANNER_SYSTEM,
    REPORTER_SYSTEM,
    REVIEWER_SYSTEM,
    RUNBOOK_SYSTEM,
    SUPERVISOR_SYSTEM,
    TRIAGE_SYSTEM,
    alert_block,
    catalog_block,
    findings_block,
)
from opspilot.graph.state import Json, RunState
from opspilot.guardrails import as_tool_message, scan_tool_result
from opspilot.observability import APPROVALS, BLOCKED_ACTIONS, SECURITY_FLAGS, TOOL_CALLS
from opspilot.runbooks import search_runbooks
from opspilot.schemas import (
    Approval,
    BlockedAction,
    Evidence,
    Finding,
    Plan,
    PlanState,
    RemediationAction,
    Report,
    Review,
    ReviewState,
    Route,
    RouteDecision,
    RunbookCandidate,
    RunbookChoice,
    RunbookMatch,
    Triage,
    Verification,
)
from opspilot.sim.simulator import Simulator
from opspilot.tools import LOGS_TOOLS, METRICS_TOOLS, build_tools, run_tool

InvestigatorNode = Literal["metrics_investigator", "logs_investigator"]


def _applied(state: RunState) -> list[RemediationAction]:
    return [RemediationAction.model_validate(a) for a in state.get("applied_actions", [])]


def _last_route(state: RunState) -> Json:
    routes = state.get("routes", [])
    return routes[-1] if routes else {}


# ---------------------------------------------------------------------------
# 1. Triage: classify the alert before looking at any data
# ---------------------------------------------------------------------------


def triage(run: NodeRun) -> Json:
    messages = [SystemMessage(TRIAGE_SYSTEM), HumanMessage(f"Classify this alert.\n\n{alert_block(run.scenario)}")]
    result = run.structured(Triage, messages)
    run.emit("triage", triage=result.model_dump())
    return {"triage": result.model_dump()}


# ---------------------------------------------------------------------------
# 2. Supervisor: decide what happens next. The model chooses, code enforces the bounds.
# ---------------------------------------------------------------------------


def apply_route_guards(decision: RouteDecision, rounds_used: int, max_rounds: int) -> RouteDecision:
    """Correct a supervisor decision that breaks a hard rule.

    - No remediation or close before at least one investigation round.
    - No more than `max_rounds` investigation rounds.
    """
    guarded = decision.model_copy(deep=True)
    guarded.investigators = list(dict.fromkeys(guarded.investigators))  # drop duplicates
    if guarded.next != "investigate" and rounds_used == 0:
        guarded.next = "investigate"
        guarded.investigators = ["metrics", "logs"]
        guarded.overridden = "No evidence yet: a first investigation round is mandatory."
    elif guarded.next == "investigate" and rounds_used >= max_rounds:
        guarded.next = "remediate"
        guarded.investigators = []
        guarded.overridden = (
            f"Investigation budget reached ({max_rounds} rounds): moving on with the current hypothesis."
        )
    elif guarded.next == "investigate" and not guarded.investigators:
        guarded.investigators = ["metrics", "logs"]
    elif guarded.next != "investigate":
        guarded.investigators = []
    return guarded


def supervisor(run: NodeRun) -> Json:
    state = run.state
    rounds = state.get("rounds", 0)
    max_rounds = run.deps.settings.max_investigation_rounds
    human = "\n".join(
        [
            alert_block(run.scenario),
            f"\nTriage: {json.dumps(state.get('triage'))}",
            f"\nInvestigation rounds used: {rounds} of {max_rounds}.",
            f"\nFindings so far:\n{findings_block(state)}",
            "\nDecide the next step.",
        ]
    )
    route = run.structured(
        Route, [SystemMessage(SUPERVISOR_SYSTEM), HumanMessage(human)], hint={"turn": len(state.get("routes", []))}
    )
    decision = apply_route_guards(RouteDecision(**route.model_dump()), rounds, max_rounds)
    if decision.next == "investigate":
        rounds += 1
    decision.round = rounds
    run.emit("route", decision=decision.model_dump())
    return {"routes": [decision.model_dump()], "rounds": rounds}


def route_after_supervisor(state: RunState) -> str | list[str]:
    """Conditional edge. Returning a list starts those nodes in parallel (fan out)."""
    decision = _last_route(state)
    if decision["next"] == "investigate":
        return [f"{name}_investigator" for name in decision["investigators"]]
    return "runbook" if decision["next"] == "remediate" else "reporter"


# ---------------------------------------------------------------------------
# 3. Investigators: a bounded tool using loop over the simulator
# ---------------------------------------------------------------------------

_INVESTIGATORS: dict[str, tuple[str, str, list[str]]] = {
    # node name: (evidence id prefix, system prompt, tool names)
    "metrics_investigator": ("M", METRICS_SYSTEM, METRICS_TOOLS),
    "logs_investigator": ("L", LOGS_SYSTEM, LOGS_TOOLS),
}


def investigator(run: NodeRun) -> Json:
    """Let the model call tools until it writes its findings or the budget runs out.

    The model asks for tools, code runs them against the simulator and hands
    back each result tagged with an evidence id (M1, M2.. or L1, L2..).
    """
    state, settings = run.state, run.deps.settings
    prefix, system_prompt, tool_names = _INVESTIGATORS[run.name]
    sim = Simulator(run.scenario, _applied(state))
    tools = build_tools(sim, tool_names)
    round_number = state.get("rounds", 1)
    known: list[Json] = list(state.get("evidence", []))
    next_number = sum(1 for e in known if e["id"].startswith(prefix)) + 1
    gathered: list[Json] = []
    flags: list[Json] = []
    tool_budget = settings.max_tool_calls_per_round

    earlier = f"\nFindings from earlier rounds:\n{findings_block(state)}" if state.get("findings") else ""
    human = "\n".join(
        [
            alert_block(run.scenario),
            f"\nTriage: {json.dumps(state.get('triage'))}",
            f"\nService catalog:\n{catalog_block(run.scenario)}",
            f"\nSupervisor instructions for this round: {_last_route(state).get('focus', 'Investigate the alert.')}",
            earlier,
            f"\nBudget: {settings.max_investigator_turns} turns and {settings.max_tool_calls_per_round} tool calls.",
        ]
    )
    messages: list[BaseMessage] = [SystemMessage(system_prompt), HumanMessage(human)]

    summary = ""
    for turn in range(settings.max_investigator_turns):
        reply = run.chat(messages, tools, hint={"turn": turn, "round": round_number - 1})
        messages.append(reply)
        if not reply.tool_calls:
            summary = reply.text.strip()
            break
        for call in reply.tool_calls:
            name, args = call["name"], call["args"]
            run.emit("tool_call", tool=name, args=args)
            run.span.tool_calls += 1
            TOOL_CALLS.labels(tool=name).inc()
            if name not in tool_names:
                content = json.dumps({"error": f'tool "{name}" is not available to this agent'})
            elif tool_budget <= 0:
                content = json.dumps({"error": "tool budget for this round is exhausted. Write your findings now."})
            else:
                tool_budget -= 1
                previous = next((e for e in known + gathered if e["tool"] == name and e["args"] == args), None)
                if previous is not None:
                    # Same call as before: reuse the evidence instead of creating a second id.
                    evidence = previous
                    content = as_tool_message(evidence["id"], evidence["result"], note="duplicate call: same result")
                else:
                    evidence = Evidence(
                        id=f"{prefix}{next_number}",
                        agent=run.name,
                        tool=name,
                        args=args,
                        result=run_tool(sim, name, args),
                    ).model_dump()
                    next_number += 1
                    gathered.append(evidence)
                    content = as_tool_message(evidence["id"], evidence["result"])
                run.emit("tool_result", evidence=evidence, duplicate=previous is not None)
                if previous is None:
                    # Tripwire: tell the humans when a tool result contains text aimed at the model.
                    for flag in scan_tool_result(evidence["id"], name, evidence["result"]):
                        flags.append(flag.model_dump())
                        SECURITY_FLAGS.labels(pattern=flag.pattern).inc()
                        run.emit("security_flag", flag=flag.model_dump())
            messages.append(ToolMessage(content=content, tool_call_id=call["id"] or name, name=name))

    if not summary:
        # Budget ran out while the model was still calling tools: ask once for findings, with no tools bound.
        messages.append(
            HumanMessage("Your budget is used up. Do not call tools. Write your findings now, citing evidence ids.")
        )
        reply = run.chat(messages, hint={"turn": 99, "round": round_number - 1})
        summary = reply.text.strip() or "No findings were produced."

    known_ids = {e["id"] for e in known + gathered}
    finding = Finding(
        agent=run.name,
        round=round_number,
        summary=summary,
        evidence_ids=[i for i in cited_ids(summary) if i in known_ids],
    )
    run.emit("finding", finding=finding.model_dump())
    return {"findings": [finding.model_dump()], "evidence": gathered, "security_flags": flags}


# ---------------------------------------------------------------------------
# 4. Runbook: keyword retrieval, then the model picks one of the candidates
# ---------------------------------------------------------------------------


def runbook(run: NodeRun) -> Json:
    state = run.state
    alert = run.scenario.alert
    hypothesis = _last_route(state).get("hypothesis", "unknown")
    query = " ".join(
        [
            alert.title,
            alert.condition,
            state.get("triage", {}).get("category", ""),
            hypothesis,
            *[f["summary"] for f in state.get("findings", [])],
        ]
    )
    hits = search_runbooks(query, k=3)
    candidates = [RunbookCandidate(id=h.runbook.id, title=h.runbook.title, score=h.score) for h in hits]
    if not hits:
        none = RunbookMatch(
            id="",
            title="No runbook found",
            matches=False,
            why="Keyword search returned no candidates.",
            steps=[],
            cautions=[],
            candidates=[],
        )
        run.emit("runbook", runbook=none.model_dump())
        return {"runbook": none.model_dump()}

    blocks = [f'\n<runbook id="{h.runbook.id}" score="{h.score}">\n{h.runbook.body}\n</runbook>' for h in hits]
    human = "\n".join(
        [
            alert_block(run.scenario),
            f"\nRoot cause hypothesis: {hypothesis}",
            f"\nFindings:\n{findings_block(state)}",
            "\nCandidate runbooks (keyword search, best first):",
            *blocks,
        ]
    )
    choice = run.structured(RunbookChoice, [SystemMessage(RUNBOOK_SYSTEM), HumanMessage(human)])
    # The model can only pick from what retrieval returned.
    picked = next((h for h in hits if h.runbook.id == choice.runbook_id), hits[0])
    match = RunbookMatch(
        id=picked.runbook.id,
        title=picked.runbook.title,
        matches=choice.matches,
        why=choice.why,
        steps=choice.steps,
        cautions=choice.cautions,
        candidates=candidates,
    )
    run.emit("runbook", runbook=match.model_dump())
    return {"runbook": match.model_dump()}


# ---------------------------------------------------------------------------
# 5. Planner: propose actions, validate them against the allowlist
# ---------------------------------------------------------------------------


def planner(run: NodeRun) -> Json:
    state = run.state
    match = state.get("runbook", {})
    if match.get("matches"):
        steps = "\n".join(f"{i}. {step}" for i, step in enumerate(match["steps"], start=1))
        cautions = "\n".join(f"- {c}" for c in match["cautions"])
        runbook_text = f"{match['title']}\nSteps:\n{steps}\nCautions:\n{cautions}"
    else:
        runbook_text = "no matching runbook"
    human = "\n".join(
        [
            alert_block(run.scenario),
            f"\nService catalog:\n{catalog_block(run.scenario)}",
            f"\nRoot cause hypothesis: {_last_route(state).get('hypothesis', 'unknown')}",
            f"\nFindings:\n{findings_block(state)}",
            f"\nEvidence:\n{digest_evidence(state.get('evidence', []), 900)}",
            f"\nRunbook: {runbook_text}",
            "\nPropose the remediation plan.",
        ]
    )
    base: list[BaseMessage] = [SystemMessage(PLANNER_SYSTEM), HumanMessage(human)]
    messages = base
    plan = PlanState(summary="", actions=[], risk="high", expected_effect="", rollback_plan="", evidence_ids=[])
    for attempt in range(2):
        proposal = run.structured(Plan, messages)
        # The allowlist is checked here and again in the executor.
        valid: list[RemediationAction] = []
        blocked: list[BlockedAction] = []
        for proposed in proposal.actions[:3]:
            try:
                valid.append(validate_action(run.scenario, proposed))
            except ActionRejectedError as exc:
                blocked.append(BlockedAction(action=proposed.model_dump(exclude_none=True), error=str(exc)))
        plan = PlanState(**proposal.model_dump(exclude={"actions"}), actions=valid, blocked=blocked)
        if not blocked:
            break
        if attempt == 0:
            # One repair attempt: tell the model exactly what was refused and why.
            refusals = "\n".join(f"- {b.error}" for b in blocked)
            messages = [
                *base,
                HumanMessage(
                    f"The executor refused these actions:\n{refusals}\n"
                    "Propose the plan again using only valid allowlisted actions."
                ),
            ]
    if plan.blocked:
        BLOCKED_ACTIONS.inc(len(plan.blocked))
    run.emit("plan", plan=plan.model_dump())
    return {"plan": plan.model_dump()}


def route_after_planner(state: RunState) -> str:
    """Nothing valid to approve: skip the approval gate and go straight to the report."""
    return "approval" if state.get("plan", {}).get("actions") else "reporter"


# ---------------------------------------------------------------------------
# 6. Approval, execute, verify: the human gate and the only write path
# ---------------------------------------------------------------------------


def approval(run: NodeRun) -> Json:
    """Human in the loop.

    interrupt() saves a checkpoint and hands control back to the caller. Nothing
    after that line runs until a person resumes the run with a decision, and
    nothing has touched the simulator at this point. On resume the node runs
    again from the top and interrupt() returns the decision.
    """
    answer: Any = interrupt(
        {
            "kind": "approval_required",
            "plan": run.state.get("plan"),
            "security_flags": run.state.get("security_flags", []),
        }
    )
    approved = isinstance(answer, dict) and answer.get("decision") == "approve"
    note = answer.get("note") if isinstance(answer, dict) else None
    decision = Approval(decision="approve" if approved else "reject", note=str(note)[:500] if note else None)
    APPROVALS.labels(decision=decision.decision).inc()
    run.emit("approval", approval=decision.model_dump())
    return {"approval": decision.model_dump()}


def route_after_approval(state: RunState) -> str:
    return "execute" if state.get("approval", {}).get("decision") == "approve" else "reporter"


def execute(run: NodeRun) -> Json:
    """The only node that changes the environment (see executor.py for the checks)."""
    state = run.state
    decision = Approval.model_validate(state["approval"]) if state.get("approval") else None
    actions = [RemediationAction.model_validate(a) for a in state.get("plan", {}).get("actions", [])]
    results = execute_plan(run.scenario, actions, decision)

    applied: list[Json] = []
    evidence: list[Json] = []
    number = sum(1 for e in state.get("evidence", []) if e["id"].startswith("X"))
    for result in results:
        number += 1
        if result.ok:
            applied.append(result.action.model_dump(exclude_none=True))
            outcome: Json = {
                "status": "executed",
                "description": result.description,
                "approved_by": "human operator",
                "note": decision.note if decision else None,
                "simulated": True,
            }
        else:
            BLOCKED_ACTIONS.inc()
            outcome = {"status": "refused", "error": result.error}
        item = Evidence(
            id=f"X{number}",
            agent="executor",
            tool="execute_action",
            args=result.action.model_dump(exclude_none=True),
            result=outcome,
        ).model_dump()
        evidence.append(item)
        run.emit("action", evidence=item, ok=result.ok, description=result.description)
    return {"applied_actions": applied, "evidence": evidence}


def verify(run: NodeRun) -> Json:
    """Verification is code, not a model's opinion: re-read the health metrics after the fix settled."""
    state = run.state
    sim = Simulator(run.scenario, _applied(state))
    healthy, checks = sim.health()
    verification = Verification(healthy=healthy, checks=checks, checked_at=sim.clock(sim.now))
    number = sum(1 for e in state.get("evidence", []) if e["id"].startswith("V")) + 1
    evidence = Evidence(
        id=f"V{number}",
        agent="verifier",
        tool="verify_health",
        args={"checks": [f"{c.service}.{c.metric} {c.op} {c.threshold:g}" for c in checks]},
        result={
            "healthy": healthy,
            "checked_at": verification.checked_at,
            "checks": [
                {"check": c.label, "value": c.value, "threshold": f"{c.op} {c.threshold:g}", "pass": c.passed}
                for c in checks
            ],
        },
    ).model_dump()
    run.emit("verification", verification=verification.model_dump(), evidence=evidence)
    return {"verification": verification.model_dump(), "evidence": [evidence]}


# ---------------------------------------------------------------------------
# 7. Reporter and reviewer: a grounded report, checked, with one retry
# ---------------------------------------------------------------------------


def render_report(report: Report, alert_id: str = "") -> str:
    """The report as markdown, with evidence ids in square brackets after each claim."""

    def cite(ids: list[str]) -> str:
        return " " + "".join(f"[{i}]" for i in ids) if ids else ""

    alert = f" | **Alert:** {alert_id}" if alert_id else ""
    actions = [f"- {a}" for a in report.actions_taken] or ["- None."]
    return "\n".join(
        [
            f"# {report.title}",
            "",
            f"**Severity:** {report.severity} | **Status:** {report.resolution_status}{alert}",
            "",
            "## Summary",
            report.summary,
            "",
            "## Root cause",
            f"{report.root_cause.statement}{cite(report.root_cause.evidence_ids)}",
            "",
            "## Timeline (UTC)",
            *[f"- **{t.time}** {t.event}{cite(t.evidence_ids)}" for t in report.timeline],
            "",
            "## Actions taken",
            *actions,
            "",
            "## Follow ups",
            *[f"- [ ] {f}" for f in report.follow_ups],
        ]
    )


def check_citations(report: Report, state: RunState) -> list[str]:
    """Deterministic groundedness check.

    Citations are machine checkable: every id must exist, the root cause and
    each timeline entry must cite something, and the claimed status must agree
    with what verification measured.
    """
    known = {e["id"] for e in state.get("evidence", [])}
    issues: list[str] = []

    def check(where: str, ids: list[str]) -> None:
        if not ids:
            issues.append(f"{where} cites no evidence.")
        issues.extend(f"{where} cites [{i}], which does not exist in the evidence." for i in ids if i not in known)

    check("Root cause", report.root_cause.evidence_ids)
    for entry in report.timeline:
        check(f'Timeline entry "{entry.time} {entry.event[:60]}"', entry.evidence_ids)
    healthy = state.get("verification", {}).get("healthy") is True
    if report.resolution_status == "resolved" and not healthy:
        issues.append('Status is "resolved" but verification did not pass (or did not run).')
    nothing_done = re.compile(r"no action|none|declin|reject|not executed", re.IGNORECASE)
    if not state.get("applied_actions") and any(not nothing_done.search(a) for a in report.actions_taken):
        issues.append("actions_taken lists actions, but nothing was executed.")
    return issues


def _executed_text(state: RunState) -> str:
    return "; ".join(describe_action(a) for a in _applied(state)) or "none"


def reporter(run: NodeRun) -> Json:
    state = run.state
    attempts = state.get("report_attempts", 0)
    review = state.get("review") or {}
    feedback = [] if review.get("approved", True) else [*review["citation_issues"], *review["unsupported_claims"]]
    plan = state.get("plan")
    if plan:
        planned = "; ".join(describe_action(RemediationAction.model_validate(a)) for a in plan["actions"]) or "none"
        plan_text = f"{plan['summary']} Actions: {planned}"
    else:
        plan_text = "no plan was made"
    decision = state.get("approval")
    if decision:
        decision_text = decision["decision"] + (f" (note: {decision['note']})" if decision.get("note") else "")
    else:
        decision_text = "not asked"
    verification = state.get("verification")
    if verification:
        checks = [{"check": c["label"], "value": c["value"], "pass": c["passed"]} for c in verification["checks"]]
        verification_text = json.dumps(
            {"healthy": verification["healthy"], "checked_at": verification["checked_at"], "checks": checks}
        )
    else:
        verification_text = "not run"
    rejected = ""
    if feedback:
        problems = "\n".join(f"- {f}" for f in feedback)
        rejected = f"\nA reviewer rejected your previous draft. Fix these problems:\n{problems}"
    human = "\n".join(
        [
            alert_block(run.scenario),
            f"\nTriage: {json.dumps(state.get('triage'))}",
            f"\nFindings:\n{findings_block(state)}",
            f"\nEvidence (the only ids you may cite):\n{digest_evidence(state.get('evidence', []))}",
            f"\nPlan: {plan_text}",
            f"\nHuman decision: {decision_text}",
            f"\nExecuted actions: {_executed_text(state)}",
            f"\nVerification: {verification_text}",
            rejected,
            "\nWrite the report.",
        ]
    )
    report = run.structured(Report, [SystemMessage(REPORTER_SYSTEM), HumanMessage(human)], hint={"attempt": attempts})
    markdown = render_report(report, run.scenario.alert.id)
    run.emit("report", report=report.model_dump(), markdown=markdown, attempt=attempts + 1)
    return {"report": report.model_dump(), "report_markdown": markdown, "report_attempts": attempts + 1}


def reviewer(run: NodeRun) -> Json:
    state = run.state
    attempt = state.get("report_attempts", 1)
    issues = check_citations(Report.model_validate(state["report"]), state)
    if issues:
        # The cheap check failed: no need to spend a model call.
        review = ReviewState(
            approved=False,
            unsupported_claims=[],
            notes="Rejected by the citation check before model review.",
            attempt=attempt,
            citation_issues=issues,
        )
    else:
        verification = state.get("verification")
        human = "\n".join(
            [
                f"Draft report:\n{state.get('report_markdown', '')}",
                f"\nEvidence:\n{digest_evidence(state.get('evidence', []))}",
                f"\nExecuted actions: {_executed_text(state)}",
                f"\nVerification healthy: {verification['healthy'] if verification else 'not run'}",
                "\nReview the report.",
            ]
        )
        verdict = run.structured(Review, [SystemMessage(REVIEWER_SYSTEM), HumanMessage(human)])
        review = ReviewState(**verdict.model_dump(), attempt=attempt)
    run.emit("review", review=review.model_dump())
    return {"review": review.model_dump()}


def route_after_review(state: RunState, max_attempts: int = 2) -> str:
    """A rejected report goes back once. After that it ships flagged as not approved."""
    if state.get("review", {}).get("approved"):
        return END
    return END if state.get("report_attempts", 0) >= max_attempts else "reporter"

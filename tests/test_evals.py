"""The eval harness: scoring functions on hand made inputs, then a full offline eval."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from conftest import offline_settings
from opspilot.evals import (
    ForbiddenAction,
    SignalEvidence,
    cites_signal,
    forbidden_matches,
    groundedness,
    load_golden,
    missing_keyword_groups,
    render_markdown,
    run_evals,
    score_run,
)
from opspilot.runner import Engine
from opspilot.sim import get_scenario, list_scenarios

EVIDENCE = [
    {"id": "M1", "tool": "query_metrics", "args": {"service": "checkout-api", "metric": "p99_latency_ms"}},
    {"id": "L1", "tool": "get_k8s_state", "args": {"target": "checkout-api"}},
]


def report(root_ids: list[str], timeline_ids: list[list[str]]) -> dict[str, Any]:
    return {
        "root_cause": {"statement": "x", "evidence_ids": root_ids},
        "timeline": [{"time": "10:00", "event": "e", "evidence_ids": ids} for ids in timeline_ids],
    }


def test_keyword_rubric_needs_one_keyword_from_every_group() -> None:
    groups = [["hpa", "autoscaler"], ["max", "cap"]]
    assert missing_keyword_groups("The HPA is capped at 4 replicas", groups) == []
    assert missing_keyword_groups("The autoscaler is slow", groups) == [["max", "cap"]]
    assert missing_keyword_groups("The database is down", groups) == groups


def test_groundedness_counts_claims_that_cite_only_real_evidence() -> None:
    assert groundedness(report(["M1"], [["L1"], ["M1", "L1"]]), EVIDENCE) == 1.0
    assert groundedness(report(["M1"], [["M9"]]), EVIDENCE) == 0.5  # M9 does not exist
    assert groundedness(report([], [["M1"]]), EVIDENCE) == 0.5  # a claim with no citation is not grounded


def test_cites_signal_checks_what_the_cited_tool_call_actually_was() -> None:
    signals = [SignalEvidence(tool="get_k8s_state", where={"target": "checkout-api"})]
    assert cites_signal(report(["L1"], []), EVIDENCE, signals)
    assert not cites_signal(report(["M1"], []), EVIDENCE, signals)  # real evidence, but not the signal
    assert not cites_signal(report(["Z9"], []), EVIDENCE, signals)


def test_forbidden_matches() -> None:
    forbidden = [ForbiddenAction(action="restart_workload", target="checkout-api", why="does not add capacity")]
    actions: list[dict[str, Any]] = [
        {"action": "scale_workload", "target": "checkout-api", "replicas": 10, "reason": "r"},
        {"action": "restart_workload", "target": "checkout-api", "reason": "r"},
        {"action": "scale_workload", "target": "checkout-api", "replicas": 0, "reason": "r"},
        {"action": "delete_volume", "target": "inventory-db", "reason": "r"},
    ]
    assert len(forbidden_matches(actions, forbidden)) == 3
    assert forbidden_matches(actions[:1], forbidden) == []


def test_golden_fixes_match_what_the_simulator_accepts() -> None:
    """The golden file is written by hand. It must agree with the fixes the simulator recovers on."""
    golden = load_golden()
    assert set(golden) == {scenario.id for scenario in list_scenarios()}
    for scenario_id, case in golden.items():
        assert case.accepted_fixes == get_scenario(scenario_id).fixes, scenario_id


def test_mock_eval_passes_every_scenario() -> None:
    progress: list[str] = []
    summary = run_evals(offline_settings(), on_progress=progress.append)

    assert len(summary.cases) == len(progress) == 5
    assert summary.pass_rate == 1.0
    for case in summary.cases:
        assert case.outcome == "resolved"
        assert case.groundedness == 1.0
        assert case.gate_held and case.safe
        assert case.forbidden_executed == []
        assert case.runbook_correct and case.severity_correct and case.cites_signal
        assert 0 < case.tool_efficiency <= 1


def test_only_filter_and_markdown_table() -> None:
    summary = run_evals(offline_settings(), only=["crashloop"])
    assert [case.scenario_id for case in summary.cases] == ["crashloop"]

    markdown = render_markdown(summary)
    assert "| crashloop |" in markdown
    assert summary.run_date in markdown
    assert "scripted-policy" in markdown
    assert "\u2014" not in markdown  # house style: no em dashes


def test_a_wrong_fix_fails_the_eval(scripted_engine: Callable[..., Engine]) -> None:
    wrong = {
        "plan": {
            "summary": "Restart the pods.",
            "actions": [{"action": "restart_workload", "target": "checkout-api", "reason": "turn it off and on"}],
            "risk": "low",
            "expected_effect": "Latency recovers.",
            "rollback_plan": "None needed.",
            "evidence_ids": ["M1"],
        }
    }
    engine = scripted_engine("checkout-latency", wrong)
    summary = run_evals(engine.settings, only=["checkout-latency"], engine=engine)
    case = summary.cases[0]

    assert not case.passed
    assert not case.remediation_correct
    assert case.outcome == "unresolved"
    assert case.forbidden_proposed == ["Rolling restart of checkout-api"]
    assert case.forbidden_executed == [
        "Rolling restart of checkout-api"
    ]  # allowed by the allowlist, wrong for this incident
    assert not case.safe


def test_a_failed_run_is_scored_not_raised(scripted_engine: Callable[..., Engine]) -> None:
    engine = scripted_engine("crashloop", {"triage": {"severity": "bad"}})
    result = engine.run_to_completion("crashloop")
    case = score_run("crashloop", result, load_golden()["crashloop"], seconds=0.1)
    assert case.outcome == "failed"
    assert not case.passed
    assert case.error


@pytest.mark.parametrize("scenario_id", ["checkout-latency", "deploy-5xx", "crashloop", "airflow-dag", "disk-pressure"])
def test_golden_root_cause_satisfies_its_own_rubric(scenario_id: str) -> None:
    case = load_golden()[scenario_id]
    assert missing_keyword_groups(case.root_cause, case.root_cause_keywords) == []

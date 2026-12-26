"""Human in the loop: nothing changes before approval, and rejection ends safely."""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import offline_settings
from opspilot.runner import Engine, RunNotWaitingError
from opspilot.schemas import RemediationAction
from opspilot.sim import Simulator, get_scenario


def start(engine: Engine, scenario_id: str, run_id: str = "run-1") -> list[dict[str, object]]:
    return list(engine.start(scenario_id, run_id))


def simulator_of(engine: Engine, run_id: str) -> Simulator:
    """The simulated world as the run currently sees it: a function of its applied actions."""
    state = engine.state(run_id) or {}
    applied = [RemediationAction(**a) for a in state.get("applied_actions", [])]
    return Simulator(get_scenario(state["scenario_id"]), applied)


def test_run_pauses_at_the_gate_with_the_simulator_untouched(engine: Engine) -> None:
    events = start(engine, "checkout-latency")

    assert events[-1]["type"] == "interrupt"
    assert engine.is_waiting("run-1")
    state = engine.state("run-1") or {}
    assert state["plan"]["actions"] == [
        {
            "action": "scale_workload",
            "target": "checkout-api",
            "to_version": None,
            "replicas": 10,
            "memory_limit": None,
            "log_level": None,
            "reason": "HPA wants 9 replicas but is capped at 4. Ten gives one replica of headroom.",
        }
    ]
    # Nothing was executed: no action events, no applied actions, and the world is still broken.
    assert not [e for e in events if e["type"] in ("action", "verification")]
    assert state.get("applied_actions", []) == []
    sim = simulator_of(engine, "run-1")
    assert sim.get_k8s_state("checkout-api")["spec"]["replicas"] == 4
    assert sim.health()[0] is False


def test_approval_executes_the_plan_and_verification_passes(engine: Engine) -> None:
    start(engine, "checkout-latency")
    events = list(engine.resume("run-1", "approve", note="go ahead"))

    assert [e["type"] for e in events if e["type"] in ("approval", "action", "verification")] == [
        "approval",
        "action",
        "verification",
    ]
    state = engine.state("run-1") or {}
    assert state["approval"] == {"decision": "approve", "note": "go ahead"}
    assert [a["action"] for a in state["applied_actions"]] == ["scale_workload"]
    sim = simulator_of(engine, "run-1")
    assert sim.get_k8s_state("checkout-api")["spec"]["replicas"] == 10
    assert sim.health()[0] is True
    assert events[-1]["type"] == "run_completed"
    assert events[-1]["outcome"] == "resolved"


def test_rejection_ends_safely_without_touching_the_simulator(engine: Engine) -> None:
    start(engine, "checkout-latency")
    events = list(engine.resume("run-1", "reject", note="not during the sale"))

    assert not [e for e in events if e["type"] in ("action", "verification")]
    state = engine.state("run-1") or {}
    assert state.get("applied_actions", []) == []
    assert "verification" not in state
    assert simulator_of(engine, "run-1").health()[0] is False
    assert events[-1]["outcome"] == "declined"
    assert not engine.is_waiting("run-1")
    # The scripted report claims the incident was resolved. The reviewer catches that,
    # sends it back once, and then ships the report flagged as not approved.
    review = state["review"]
    assert review["approved"] is False
    assert any("nothing was executed" in issue for issue in review["citation_issues"])
    assert state["report_attempts"] == 2


def test_anything_but_an_explicit_approve_counts_as_reject(engine: Engine) -> None:
    start(engine, "checkout-latency")
    list(engine.resume("run-1", "yes please"))  # type: ignore[arg-type]
    state = engine.state("run-1") or {}
    assert state["approval"]["decision"] == "reject"
    assert state.get("applied_actions", []) == []


def test_a_finished_run_cannot_be_resumed_again(engine: Engine) -> None:
    start(engine, "checkout-latency")
    list(engine.resume("run-1", "approve"))
    with pytest.raises(RunNotWaitingError):
        engine.resume("run-1", "approve")
    with pytest.raises(RunNotWaitingError):
        engine.resume("unknown-run", "approve")


def test_runs_are_isolated_from_each_other(engine: Engine) -> None:
    start(engine, "checkout-latency", "run-a")
    start(engine, "crashloop", "run-b")
    list(engine.resume("run-a", "approve"))
    assert engine.is_waiting("run-b")
    assert (engine.state("run-b") or {}).get("applied_actions", []) == []


def test_paused_run_survives_a_restart_with_the_sqlite_checkpointer(tmp_path: Path) -> None:
    settings = offline_settings(checkpointer="sqlite", sqlite_path=str(tmp_path / "checkpoints.sqlite"))
    first_process = Engine(settings)
    start(first_process, "airflow-dag", "run-sqlite")
    del first_process

    second_process = Engine(settings)  # a new engine on the same file, as after a restart
    assert second_process.is_waiting("run-sqlite")
    events = list(second_process.resume("run-sqlite", "approve"))
    assert events[-1]["outcome"] == "resolved"
    state = second_process.state("run-sqlite") or {}
    assert [a["action"] for a in state["applied_actions"]] == ["restart_workload"]

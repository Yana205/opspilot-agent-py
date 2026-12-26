"""The Python simulator must return the same data as the TypeScript one.

tests/fixtures/ts_parity.json was produced by running the TypeScript simulator
for every scenario, before and after its first known fix.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from opspilot.schemas import RemediationAction
from opspilot.sim import Simulator, get_scenario, list_scenarios
from opspilot.sim.dynamics import K8S_STATE
from opspilot.sim.noise import hash_string, noise_at

PARITY: dict[str, Any] = json.loads((Path(__file__).parent / "fixtures" / "ts_parity.json").read_text())
CASES = [(s.id, label) for s in list_scenarios() for label in ("before", "after")]


def drop_none(value: Any) -> Any:
    """JSON from TypeScript omits undefined fields; ours has explicit nulls. Normalise both."""
    if isinstance(value, dict):
        return {k: drop_none(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_none(v) for v in value]
    return value


def simulator_for(scenario_id: str, label: str) -> Simulator:
    applied = [RemediationAction(**a) for a in PARITY["applied"][scenario_id]] if label == "after" else []
    return Simulator(get_scenario(scenario_id), applied)


def test_prng_matches_typescript() -> None:
    for key, expected in PARITY["hash"]:
        assert hash_string(key) == expected
    for key, index, expected in PARITY["noise"]:
        assert noise_at(key, index) == pytest.approx(expected, abs=1e-12)


@pytest.mark.parametrize(("scenario_id", "label"), CASES)
def test_metrics_match_typescript(scenario_id: str, label: str) -> None:
    sim = simulator_for(scenario_id, label)
    for expected in PARITY["metrics"][f"{scenario_id}:{label}"]:
        actual = sim.query_metrics(expected["service"], expected["metric"], 60)
        assert actual == expected


@pytest.mark.parametrize(("scenario_id", "label"), CASES)
def test_logs_changes_events_match_typescript(scenario_id: str, label: str) -> None:
    sim = simulator_for(scenario_id, label)
    key = f"{scenario_id}:{label}"
    for expected in PARITY["logs"][key]:
        assert sim.search_logs(expected["service"], limit=40, since_minutes=720) == expected
    assert drop_none(sim.list_recent_changes()) == PARITY["changes"][key]
    assert sim.get_k8s_events() == PARITY["events"][key]


@pytest.mark.parametrize(("scenario_id", "label"), CASES)
def test_k8s_state_and_health_match_typescript(scenario_id: str, label: str) -> None:
    sim = simulator_for(scenario_id, label)
    key = f"{scenario_id}:{label}"
    assert K8S_STATE[scenario_id](sim.applied, sim.recovered) == PARITY["k8s"][key]
    healthy, checks = sim.health()
    expected = PARITY["health"][key]
    assert healthy == expected["healthy"]
    assert [(c.metric, c.value, c.passed) for c in checks] == [
        (c["metric"], c["value"], c["pass"]) for c in expected["checks"]
    ]

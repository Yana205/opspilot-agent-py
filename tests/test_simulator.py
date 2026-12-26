"""The simulated observability backend."""

from __future__ import annotations

import pytest

from opspilot.schemas import RemediationAction
from opspilot.sim import Simulator, get_scenario, list_scenarios
from opspilot.sim.simulator import action_satisfies, is_recovered, parse_memory_mib


def test_five_scenarios_are_loaded() -> None:
    assert {s.id for s in list_scenarios()} == {
        "airflow-dag",
        "checkout-latency",
        "crashloop",
        "deploy-5xx",
        "disk-pressure",
    }


def test_unknown_scenario_lists_the_known_ones() -> None:
    with pytest.raises(KeyError, match="checkout-latency"):
        get_scenario("nope")


def test_simulator_is_deterministic() -> None:
    scenario = get_scenario("checkout-latency")
    first = Simulator(scenario).query_metrics("checkout-api", "p99_latency_ms")
    second = Simulator(scenario).query_metrics("checkout-api", "p99_latency_ms")
    assert first == second


def test_metric_shows_the_incident() -> None:
    result = Simulator(get_scenario("checkout-latency")).query_metrics("checkout-api", "p99_latency_ms", 60)
    assert result["stats"]["first"] < 300
    assert result["stats"]["last"] > 2000
    assert len(result["points"]) == 31  # 60 minutes at 2 minute steps, both ends included


def test_window_is_clamped() -> None:
    sim = Simulator(get_scenario("checkout-latency"))
    assert sim.query_metrics("checkout-api", "p99_latency_ms", 9999)["window_minutes"] == 180
    assert sim.query_metrics("checkout-api", "p99_latency_ms", 1)["window_minutes"] == 10


def test_unknown_service_and_metric_return_errors_not_exceptions() -> None:
    sim = Simulator(get_scenario("checkout-latency"))
    assert "unknown service" in sim.query_metrics("nope", "x")["error"]
    assert "unknown metric" in sim.query_metrics("checkout-api", "nope")["error"]
    assert "unknown service" in sim.search_logs("nope")["error"]
    assert "no workload or node" in sim.get_k8s_state("nope")["error"]


def test_log_search_needs_every_word_and_respects_level() -> None:
    sim = Simulator(get_scenario("deploy-5xx"))
    errors = sim.search_logs("orders-api", query="TypeError currency", level="error")
    assert errors["total_matches"] > 0
    assert all(line["level"] == "ERROR" for line in errors["lines"])
    assert sim.search_logs("orders-api", query="TypeError banana")["total_matches"] == 0


def test_after_fix_logs_are_hidden_until_the_fix_is_applied() -> None:
    scenario = get_scenario("deploy-5xx")
    assert Simulator(scenario).search_logs("orders-api", query="v3.7.4")["total_matches"] == 0
    rollback = RemediationAction(action="rollback_deploy", target="orders-api", to_version="v3.7.4")
    assert Simulator(scenario, [rollback]).search_logs("orders-api", query="v3.7.4")["total_matches"] == 1


@pytest.mark.parametrize("scenario", list_scenarios(), ids=lambda s: s.id)
def test_every_scenario_is_unhealthy_before_and_healthy_after_its_fix(scenario) -> None:  # type: ignore[no-untyped-def]
    healthy_before, _ = Simulator(scenario).health()
    assert not healthy_before
    fix = [RemediationAction(**match.model_dump(exclude_none=True)) for match in scenario.fixes[0]]
    healthy_after, checks = Simulator(scenario, fix).health()
    assert healthy_after, checks


def test_wrong_action_does_not_recover_the_incident() -> None:
    scenario = get_scenario("checkout-latency")
    restart = RemediationAction(action="restart_workload", target="checkout-api")
    assert not is_recovered(scenario, [restart])
    healthy, _ = Simulator(scenario, [restart]).health()
    assert not healthy


def test_a_fix_with_two_actions_needs_both() -> None:
    scenario = get_scenario("disk-pressure")
    quiet = RemediationAction(action="set_log_level", target="payments-gateway", log_level="info")
    prune = RemediationAction(action="prune_logs", target="node-7")
    assert not is_recovered(scenario, [quiet])
    assert not is_recovered(scenario, [prune])
    assert is_recovered(scenario, [quiet, prune])


def test_action_matching_uses_minimums() -> None:
    scenario = get_scenario("checkout-latency")
    required = scenario.fixes[0][0]  # scale to at least 8 replicas
    assert action_satisfies(RemediationAction(action="scale_workload", target="checkout-api", replicas=10), required)
    assert not action_satisfies(RemediationAction(action="scale_workload", target="checkout-api", replicas=6), required)


def test_parse_memory() -> None:
    assert parse_memory_mib("512Mi") == 512
    assert parse_memory_mib("3Gi") == 3072
    assert parse_memory_mib("lots") != parse_memory_mib("lots")  # NaN is not equal to itself

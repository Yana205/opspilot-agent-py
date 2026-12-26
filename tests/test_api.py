"""The HTTP API: start a run, follow it over SSE, approve or reject, probes and metrics."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import offline_settings, wait_until
from opspilot.api import AlertmanagerWebhook, create_app, scenario_for_alert


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(create_app(offline_settings())) as test_client:
        yield test_client


def start(client: TestClient, **body: Any) -> str:
    response = client.post("/runs", json=body)
    assert response.status_code == 202, response.text
    run_id: str = response.json()["run_id"]
    return run_id


def status_of(client: TestClient, run_id: str) -> str:
    status: str = client.get(f"/runs/{run_id}").json()["status"]
    return status


def wait_for_status(client: TestClient, run_id: str, status: str) -> dict[str, Any]:
    wait_until(lambda: status_of(client, run_id) == status)
    view: dict[str, Any] = client.get(f"/runs/{run_id}").json()
    return view


def read_sse(client: TestClient, url: str, headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Read a server sent event stream to its end and return the decoded `data:` payloads."""
    events = []
    with client.stream("GET", url, headers=headers) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            if line.startswith("data:"):
                events.append(json.loads(line.removeprefix("data:").strip()))
    return events


# -- probes and metadata ---------------------------------------------------------


def test_health_and_readiness(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz").json()
    assert ready["status"] == "ready"
    assert ready["provider"] == "mock"
    assert ready["scenarios"] == 5


def test_scenarios_are_listed_without_the_answers(client: TestClient) -> None:
    scenarios = client.get("/scenarios").json()
    assert len(scenarios) == 5
    assert set(scenarios[0]) == {"id", "title", "blurb", "category", "alert"}


def test_openapi_schema_documents_the_run_endpoints(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert {
        "/runs",
        "/runs/{run_id}",
        "/runs/{run_id}/approve",
        "/runs/{run_id}/reject",
        "/runs/{run_id}/events",
    } <= set(paths)


# -- the run lifecycle ------------------------------------------------------------


def test_run_waits_for_approval_then_completes(client: TestClient) -> None:
    run_id = start(client, scenario_id="checkout-latency")
    waiting = wait_for_status(client, run_id, "awaiting_approval")
    assert waiting["plan"]["actions"][0]["action"] == "scale_workload"
    assert waiting["applied_actions"] == []
    assert waiting["outcome"] is None

    approved = client.post(f"/runs/{run_id}/approve", json={"note": "ok"})
    assert approved.status_code == 202
    done = wait_for_status(client, run_id, "completed")
    assert done["outcome"] == "resolved"
    assert done["approval"] == {"decision": "approve", "note": "ok"}
    assert [a["action"] for a in done["applied_actions"]] == ["scale_workload"]
    assert done["verification"]["healthy"] is True
    assert done["report_markdown"].startswith("# ")
    assert done["usage"]["llm_calls"] == 13
    assert {span["node"] for span in done["trace"]} >= {"triage", "planner", "execute", "reviewer"}


def test_reject_completes_without_applying_anything(client: TestClient) -> None:
    run_id = start(client, scenario_id="crashloop")
    wait_for_status(client, run_id, "awaiting_approval")
    assert client.post(f"/runs/{run_id}/reject").status_code == 202  # the body is optional
    done = wait_for_status(client, run_id, "completed")
    assert done["outcome"] == "declined"
    assert done["applied_actions"] == []
    assert done["verification"] is None


def test_deciding_twice_or_too_early_is_a_conflict(client: TestClient) -> None:
    run_id = start(client, scenario_id="checkout-latency")
    wait_for_status(client, run_id, "awaiting_approval")
    client.post(f"/runs/{run_id}/approve")
    wait_for_status(client, run_id, "completed")
    again = client.post(f"/runs/{run_id}/approve")
    assert again.status_code == 409
    assert "not awaiting approval" in again.json()["detail"]


def test_unknown_run_and_unknown_scenario_are_404(client: TestClient) -> None:
    assert client.get("/runs/nope").status_code == 404
    assert client.post("/runs/nope/approve").status_code == 404
    assert client.get("/runs/nope/events").status_code == 404
    missing = client.post("/runs", json={"scenario_id": "nope"})
    assert missing.status_code == 404
    assert "checkout-latency" in missing.json()["detail"]


def test_request_validation(client: TestClient) -> None:
    assert client.post("/runs", json={}).status_code == 422
    both = {"scenario_id": "crashloop", "alert": {"alerts": [{"labels": {"service": "orders-api"}}]}}
    assert client.post("/runs", json=both).status_code == 422
    assert client.post("/runs", json={"alert": {"alerts": []}}).status_code == 422


# -- Alertmanager payloads ----------------------------------------------------------


def test_alertmanager_payload_is_matched_by_service(client: TestClient) -> None:
    payload = {
        "receiver": "opspilot",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "High5xxRate", "service": "orders-api", "severity": "page"},
                "annotations": {"summary": "5xx above 5%"},
                "startsAt": "2026-01-01T10:00:00Z",
            }
        ],
    }
    run_id = start(client, alert=payload, auto_approve=True)
    done = wait_for_status(client, run_id, "completed")
    assert done["scenario_id"] == "deploy-5xx"
    assert done["outcome"] == "resolved"


def test_alert_matching_rules() -> None:
    def webhook(labels: dict[str, str]) -> AlertmanagerWebhook:
        return AlertmanagerWebhook.model_validate({"alerts": [{"labels": labels}]})

    assert scenario_for_alert(webhook({"scenario": "crashloop", "service": "orders-api"})).id == "crashloop"
    assert scenario_for_alert(webhook({"node": "node-7"})).id == "disk-pressure"
    with pytest.raises(KeyError, match="no simulated scenario"):
        scenario_for_alert(webhook({"service": "billing"}))


def test_unmatched_alert_is_404(client: TestClient) -> None:
    response = client.post("/runs", json={"alert": {"alerts": [{"labels": {"service": "billing"}}]}})
    assert response.status_code == 404


# -- server sent events ---------------------------------------------------------------


def test_sse_streams_a_whole_auto_approved_run(client: TestClient) -> None:
    run_id = start(client, scenario_id="deploy-5xx", auto_approve=True)
    events = read_sse(client, f"/runs/{run_id}/events")

    types = [event["type"] for event in events]
    assert types[0] == "run_started"
    assert types[-1] == "run_completed"
    assert [event["seq"] for event in events] == list(range(len(events)))
    for expected in (
        "node_start",
        "tool_call",
        "tool_result",
        "token",
        "security_flag",
        "interrupt",
        "approval",
        "action",
    ):
        assert expected in types, expected
    assert types.index("interrupt") < types.index("approval") < types.index("action") < types.index("verification")
    assert events[-1]["outcome"] == "resolved"


def test_sse_without_follow_ends_at_the_approval_gate_and_can_resume(client: TestClient) -> None:
    run_id = start(client, scenario_id="checkout-latency")
    wait_for_status(client, run_id, "awaiting_approval")

    first = read_sse(client, f"/runs/{run_id}/events?follow=false")
    assert first[-1]["type"] == "interrupt"
    assert first[-1]["plan"]["actions"][0]["replicas"] == 10

    client.post(f"/runs/{run_id}/approve")
    wait_for_status(client, run_id, "completed")
    # Reconnect the way a browser EventSource does: with the id of the last event it saw.
    rest = read_sse(client, f"/runs/{run_id}/events", headers={"Last-Event-ID": str(first[-1]["seq"])})
    assert rest[0]["seq"] == first[-1]["seq"] + 1
    assert rest[-1]["type"] == "run_completed"
    # The query parameter does the same thing.
    assert read_sse(client, f"/runs/{run_id}/events?from_seq={rest[-1]['seq']}") == [rest[-1]]


# -- metrics, auth, configuration --------------------------------------------------------


def test_metrics_endpoint_exposes_the_shared_metric_names(client: TestClient) -> None:
    run_id = start(client, scenario_id="deploy-5xx", auto_approve=True)
    wait_for_status(client, run_id, "completed")
    text = client.get("/metrics").text
    for line in (
        'opspilot_runs_total{outcome="resolved",provider="mock"}',
        'opspilot_tool_calls_total{tool="search_logs"}',
        'opspilot_approvals_total{decision="approve"}',
        'opspilot_llm_calls_total{agent="triage",model="scripted-policy",provider="mock"}',
        'opspilot_llm_tokens_total{direction="input",provider="mock"}',
        'opspilot_security_flags_total{pattern="ignore_instructions"}',
        'opspilot_node_duration_seconds_count{node="planner"}',
        "opspilot_runs_in_flight 0.0",
    ):
        assert line in text, line


def test_bearer_token_protects_the_endpoints_that_change_something() -> None:
    app = create_app(offline_settings(api_token="s3cret"))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert client.post("/runs", json={"scenario_id": "crashloop"}).status_code == 401
        wrong = {"Authorization": "Bearer nope"}
        assert client.post("/runs", json={"scenario_id": "crashloop"}, headers=wrong).status_code == 401
        right = {"Authorization": "Bearer s3cret"}
        run_id = client.post("/runs", json={"scenario_id": "crashloop"}, headers=right).json()["run_id"]
        wait_until(lambda: client.get(f"/runs/{run_id}").json()["status"] == "awaiting_approval")
        assert client.post(f"/runs/{run_id}/approve").status_code == 401
        assert client.post(f"/runs/{run_id}/approve", headers=right).status_code == 202


def test_auto_approve_can_be_disabled_by_configuration() -> None:
    with TestClient(create_app(offline_settings(allow_auto_approve=False))) as client:
        response = client.post("/runs", json={"scenario_id": "crashloop", "auto_approve": True})
        assert response.status_code == 403


def test_a_paused_run_is_still_known_after_a_restart(tmp_path: Path) -> None:
    settings = offline_settings(checkpointer="sqlite", sqlite_path=str(tmp_path / "runs.sqlite"))
    with TestClient(create_app(settings)) as before:
        run_id = start(before, scenario_id="disk-pressure")
        wait_for_status(before, run_id, "awaiting_approval")

    with TestClient(create_app(settings)) as after:  # a new app on the same checkpoint file
        view = after.get(f"/runs/{run_id}").json()
        assert view["status"] == "awaiting_approval"
        assert [a["action"] for a in view["plan"]["actions"]] == ["set_log_level", "prune_logs"]
        assert after.post(f"/runs/{run_id}/approve").status_code == 202
        done = wait_for_status(after, run_id, "completed")
        assert done["outcome"] == "resolved"
        assert len(done["applied_actions"]) == 2

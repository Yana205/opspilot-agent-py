"""Scenario fixtures: the synthetic world an incident happens in.

Each scenario is a JSON file in opspilot/data/scenarios. The files are exported
from the TypeScript OpsPilot fixtures (see scripts/export_from_ts.ts), so both
implementations investigate exactly the same incidents.
Time is in minutes relative to the moment the alert fired (t = 0, negative = past).
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any, Literal

from pydantic import BaseModel, Field


class Alert(BaseModel):
    id: str
    title: str
    service: str
    namespace: str
    environment: str
    source: str
    condition: str
    description: str
    labels: dict[str, str]


class Incident(BaseModel):
    """How a metric misbehaves: starts at `start`, ramps over `ramp` minutes to `to`."""

    start: float
    ramp: float
    to: float


class ActionMatch(BaseModel):
    """A partial action used to ask "has something like this been applied?"."""

    action: str
    target: str | None = None
    to_version: str | None = None
    replicas: int | None = None
    memory_limit: str | None = None
    log_level: str | None = None


class SeriesSpec(BaseModel):
    """Recipe for one metric time series."""

    unit: str
    baseline: float
    noise: float = 0.03
    incident: Incident | None = None
    integer: bool = False
    # Value the series settles at after a fix. Defaults to `baseline`.
    recovered_to: float | None = None
    # True when the settled value depends on the applied action (see dynamics.py).
    recovered_to_dynamic: bool = False
    # By default a series recovers when the scenario is fixed. These two override that.
    never_recovers: bool = False
    recovers_when: ActionMatch | None = None


class ServiceDef(BaseModel):
    name: str
    kind: Literal["deployment", "node", "database", "job"]
    namespace: str
    description: str
    depends_on: list[str] = Field(default_factory=list)
    metrics: dict[str, SeriesSpec]


class LogLine(BaseModel):
    t: float
    service: str
    level: Literal["DEBUG", "INFO", "WARN", "ERROR"]
    message: str
    after_fix: bool = False  # only visible once the incident is fixed


class ChangeEvent(BaseModel):
    t: float
    service: str
    kind: Literal["deploy", "config", "secret", "artifact"]
    version: str | None = None
    previous_version: str | None = None
    description: str
    author: str


class K8sEvent(BaseModel):
    t: float
    target: str
    type: Literal["Normal", "Warning"]
    reason: str
    message: str
    after_fix: bool = False


class HealthCheck(BaseModel):
    service: str
    metric: str
    op: Literal["<", ">"]
    threshold: float
    label: str


class Scenario(BaseModel):
    id: str
    title: str
    blurb: str
    category: str
    fired_at: str  # wall clock time of t = 0, ISO 8601
    alert: Alert
    services: list[ServiceDef]
    logs: list[LogLine]
    changes: list[ChangeEvent]
    events: list[K8sEvent]
    health: list[HealthCheck]
    # Any one of these action sets fixes the incident.
    fixes: list[list[ActionMatch]]

    def service(self, name: str) -> ServiceDef | None:
        return next((s for s in self.services if s.name == name), None)

    def service_names(self) -> list[str]:
        return [s.name for s in self.services]


def _data_file(folder: str, name: str) -> Any:
    path = resources.files("opspilot") / "data" / folder / name
    return json.loads(path.read_text(encoding="utf-8"))


@lru_cache
def list_scenarios() -> list[Scenario]:
    """All scenarios, in a stable order."""
    folder = resources.files("opspilot") / "data" / "scenarios"
    names = sorted(item.name for item in folder.iterdir() if item.name.endswith(".json"))
    return [Scenario.model_validate(_data_file("scenarios", name)) for name in names]


def get_scenario(scenario_id: str) -> Scenario:
    """Look a scenario up by id. Raises KeyError with the known ids when it does not exist."""
    for scenario in list_scenarios():
        if scenario.id == scenario_id:
            return scenario
    known = ", ".join(s.id for s in list_scenarios())
    raise KeyError(f'unknown scenario "{scenario_id}". Known scenarios: {known}')


@lru_cache
def load_mock_script(scenario_id: str) -> dict[str, Any]:
    """What the scripted (offline) model answers for a scenario."""
    script: dict[str, Any] = _data_file("mock_scripts", f"{scenario_id}.json")
    return script

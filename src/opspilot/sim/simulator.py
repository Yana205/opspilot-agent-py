"""The simulated observability backend for one scenario.

A Simulator is a pure function of (scenario, applied actions): nothing is
stored between calls. That is what makes a paused run safe to resume in
another process: rebuild the simulator from the run state and you get the
same world back.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from opspilot.schemas import HealthCheckResult, RemediationAction
from opspilot.sim.dynamics import K8S_STATE, RECOVERED_TO
from opspilot.sim.noise import noise_at
from opspilot.sim.scenario import ActionMatch, LogLine, Scenario, SeriesSpec

FIX_SETTLE_MINUTES = 12  # minutes the virtual clock advances once a remediation has run
STEP_MINUTES = 2  # step between metric samples
_RECOVERY_RAMP_MINUTES = 5


def parse_memory_mib(value: str | None) -> float:
    """'512Mi' -> 512.0, '3Gi' -> 3072.0. Returns NaN when the text is not a memory size."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(Mi|Gi|M|G)?", (value or "").strip(), flags=re.IGNORECASE)
    if not match:
        return math.nan
    number = float(match.group(1))
    unit = (match.group(2) or "Mi").lower()
    return number * 1024 if unit.startswith("g") else number


def action_satisfies(applied: RemediationAction, required: ActionMatch) -> bool:
    """Does an applied action satisfy one required action of a fix?"""
    if applied.action != required.action:
        return False
    if required.target and applied.target != required.target:
        return False
    if required.to_version and applied.to_version != required.to_version:
        return False
    if required.replicas is not None and (applied.replicas or 0) < required.replicas:
        return False
    if required.memory_limit and not (
        parse_memory_mib(applied.memory_limit) >= parse_memory_mib(required.memory_limit)
    ):
        return False
    return not (required.log_level and (applied.log_level or "").lower() != required.log_level.lower())


def is_recovered(scenario: Scenario, applied: list[RemediationAction]) -> bool:
    """True when every action of at least one fix has been applied."""
    return any(all(any(action_satisfies(a, req) for a in applied) for req in fix) for fix in scenario.fixes)


def _smooth(p: float) -> float:
    """Smoothstep: eases a 0..1 progress value so ramps have no sharp corners."""
    x = min(1.0, max(0.0, p))
    return x * x * (3 - 2 * x)


def _round_half_up(value: float, digits: int = 0) -> float:
    """Round like JavaScript's Math.round (Python's round() rounds half to even)."""
    factor: int = 10**digits
    return math.floor(value * factor + 0.5) / factor


def _clamp(value: float | None, low: int, high: int, default: int) -> int:
    return min(high, max(low, round(value if value is not None else default)))


class Simulator:
    def __init__(self, scenario: Scenario, applied: list[RemediationAction] | None = None) -> None:
        self.scenario = scenario
        self.applied = applied or []
        self.recovered = is_recovered(scenario, self.applied)
        # Current virtual time, in minutes after the alert fired.
        self.now = FIX_SETTLE_MINUTES if self.applied else 0
        self._fired_at = datetime.fromisoformat(scenario.fired_at.replace("Z", "+00:00")).astimezone(UTC)

    # -- time helpers -------------------------------------------------------

    def clock(self, t: float) -> str:
        """Wall clock HH:MM for a time relative to the alert."""
        return (self._fired_at + timedelta(minutes=t)).strftime("%H:%M")

    def _when(self, t: float) -> str:
        """HH:MM for recent entries, or a relative marker ("3d ago") for older ones."""
        if t > -600:
            return self.clock(t)
        days = int(_round_half_up(-t / 1440))
        return f"{days}d ago" if days >= 1 else f"{int(_round_half_up(-t / 60))}h ago"

    def _unknown_service(self, name: str) -> dict[str, Any]:
        known = ", ".join(self.scenario.service_names())
        return {"error": f'unknown service "{name}". Known services: {known}'}

    # -- service catalog ----------------------------------------------------

    def catalog(self) -> list[dict[str, Any]]:
        """Service catalog handed to the agents (the kind of thing a CMDB would return)."""
        return [
            {
                "name": s.name,
                "kind": s.kind,
                "namespace": s.namespace,
                "description": s.description,
                "depends_on": s.depends_on,
                "metrics": list(s.metrics),
            }
            for s in self.scenario.services
        ]

    # -- metrics ------------------------------------------------------------

    def _series_is_fixed(self, spec: SeriesSpec) -> bool:
        if spec.never_recovers:
            return False
        if spec.recovers_when is not None:
            return any(action_satisfies(a, spec.recovers_when) for a in self.applied)
        return self.recovered

    def _value_at(self, service: str, metric: str, spec: SeriesSpec, t: float) -> float:
        value = spec.baseline
        if spec.incident and t >= spec.incident.start:
            progress = (t - spec.incident.start) / max(spec.incident.ramp, 0.001)
            value = spec.baseline + (spec.incident.to - spec.baseline) * _smooth(progress)
        if t > 0 and self._series_is_fixed(spec):
            dynamic = RECOVERED_TO.get((self.scenario.id, service, metric))
            if spec.recovered_to_dynamic and dynamic is not None:
                target = dynamic(self.applied)
            else:
                target = spec.recovered_to if spec.recovered_to is not None else spec.baseline
            value = value + (target - value) * _smooth(t / _RECOVERY_RAMP_MINUTES)
        key = f"{self.scenario.id}:{service}:{metric}"
        index = int(_round_half_up(t / STEP_MINUTES))
        value = max(0.0, value * (1 + spec.noise * noise_at(key, index)))
        return int(_round_half_up(value)) if spec.integer else _round_half_up(value, 2)

    def query_metrics(self, service: str, metric: str, window_minutes: float | None = None) -> dict[str, Any]:
        svc = self.scenario.service(service)
        if svc is None:
            return self._unknown_service(service)
        spec = svc.metrics.get(metric)
        if spec is None:
            return {"error": f'unknown metric "{metric}" for {svc.name}. Available: {", ".join(svc.metrics)}'}
        window = _clamp(window_minutes, 10, 180, default=60)
        end = (self.now // STEP_MINUTES) * STEP_MINUTES
        times = range(end - window, end + 1, STEP_MINUTES)
        values = [self._value_at(svc.name, metric, spec, t) for t in times]
        points = [[self.clock(t), value] for t, value in zip(times, values, strict=True)]
        return {
            "service": svc.name,
            "metric": metric,
            "unit": spec.unit,
            "step_minutes": STEP_MINUTES,
            "window_minutes": window,
            "points": points,  # [HH:MM, value] pairs, oldest first
            "stats": {"min": min(values), "max": max(values), "first": values[0], "last": values[-1]},
        }

    # -- logs ---------------------------------------------------------------

    def _visible_logs(self) -> list[LogLine]:
        return [line for line in self.scenario.logs if line.t <= self.now and (not line.after_fix or self.recovered)]

    def search_logs(
        self,
        service: str,
        query: str | None = None,
        level: str | None = None,
        limit: float | None = None,
        since_minutes: float | None = None,
    ) -> dict[str, Any]:
        if self.scenario.service(service) is None:
            return self._unknown_service(service)
        since = self.now - _clamp(since_minutes, 5, 720, default=90)
        wanted_level = level.upper() if level else None
        terms = (query or "").lower().split()
        in_scope = [line for line in self._visible_logs() if line.service == service and line.t >= since]
        level_counts: dict[str, int] = {}
        for line in in_scope:
            level_counts[line.level] = level_counts.get(line.level, 0) + 1
        matches = [
            line
            for line in in_scope
            if (wanted_level is None or line.level == wanted_level)
            and all(term in line.message.lower() for term in terms)
        ]
        matches.sort(key=lambda line: line.t)
        keep = _clamp(limit, 1, 40, default=20)
        return {
            "service": service,
            "query": query or "",
            "level": wanted_level or "any",
            "total_matches": len(matches),
            "level_counts": level_counts,
            "first_match_at": self.clock(matches[0].t) if matches else None,
            # Most recent matches, oldest first.
            "lines": [
                {"time": self.clock(line.t), "level": line.level, "message": line.message} for line in matches[-keep:]
            ],
        }

    # -- change history -----------------------------------------------------

    def list_recent_changes(self, service: str | None = None, since_minutes: float | None = None) -> dict[str, Any]:
        known = self.scenario.service(service) is not None if service else True
        if service and not known and not any(c.service == service for c in self.scenario.changes):
            return self._unknown_service(service)
        since = self.now - _clamp(since_minutes, 10, 60 * 24 * 14, default=60 * 24)
        changes = [
            c for c in self.scenario.changes if since <= c.t <= self.now and (not service or c.service == service)
        ]
        changes.sort(key=lambda c: c.t)
        return {
            "scope": service or "all services",
            "changes": [
                {
                    "time": self._when(c.t),
                    "minutes_before_alert": int(_round_half_up(-c.t)),
                    "service": c.service,
                    "kind": c.kind,
                    "version": c.version,
                    "previous_version": c.previous_version,
                    "description": c.description,
                    "author": c.author,
                }
                for c in changes
            ],
        }

    # -- Kubernetes ---------------------------------------------------------

    def get_k8s_state(self, target: str) -> dict[str, Any]:
        states = K8S_STATE[self.scenario.id](self.applied, self.recovered)
        for state in states:
            if state["target"] == target:
                return state
        known = ", ".join(str(state["target"]) for state in states)
        return {"error": f'no workload or node named "{target}". Known targets: {known}'}

    def get_k8s_events(self, target: str | None = None, since_minutes: float | None = None) -> dict[str, Any]:
        since = self.now - _clamp(since_minutes, 5, 1440, default=120)
        events = [
            e
            for e in self.scenario.events
            if since <= e.t <= self.now
            and (not e.after_fix or self.recovered)
            and (not target or e.target == target or target in e.message)
        ]
        events.sort(key=lambda e: e.t)
        return {
            "scope": target or "all",
            "events": [
                {"time": self.clock(e.t), "type": e.type, "target": e.target, "reason": e.reason, "message": e.message}
                for e in events
            ],
        }

    # -- health -------------------------------------------------------------

    def health(self) -> tuple[bool, list[HealthCheckResult]]:
        """Evaluate the scenario's health checks against the latest metric values.

        Returns (all checks passed, the individual check results).
        """
        checks: list[HealthCheckResult] = []
        for check in self.scenario.health:
            result = self.query_metrics(check.service, check.metric, window_minutes=10)
            value = float(result["stats"]["last"]) if "error" not in result else math.nan
            passed = value < check.threshold if check.op == "<" else value > check.threshold
            checks.append(HealthCheckResult(**check.model_dump(), value=value, passed=passed))
        return all(c.passed for c in checks), checks

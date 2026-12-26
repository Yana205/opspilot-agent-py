"""The remediation allowlist.

Only the six action types below exist. Anything else, or any of these with
parameters outside its bounds, is refused no matter what a model (or text a
model read in a log line) asks for. There is deliberately no "delete" action.
"""

from __future__ import annotations

import re
from typing import Any

from opspilot.schemas import RemediationAction
from opspilot.sim.scenario import Scenario
from opspilot.sim.simulator import parse_memory_mib

ACTION_DESCRIPTIONS: dict[str, str] = {
    "rollback_deploy": "Roll a workload or artifact pointer back to a previous version (needs to_version).",
    "restart_workload": "Rolling restart of a deployment.",
    "scale_workload": (
        "Set the replica count of a deployment, raising the HPA ceiling if needed (needs replicas, 1 to 20)."
    ),
    "set_memory_limit": (
        "Change the container memory limit of a deployment (needs memory_limit such as 3Gi, at most 8Gi)."
    ),
    "set_log_level": "Change the log level of a deployment (needs log_level: debug, info, warn or error).",
    "prune_logs": "Delete rotated container logs on a node to reclaim disk.",
}
ALLOWED_ACTIONS = list(ACTION_DESCRIPTIONS)

_DEPLOYMENT_ONLY = {"restart_workload", "scale_workload", "set_memory_limit", "set_log_level"}
_LOG_LEVELS = {"debug", "info", "warn", "error"}
MIN_REPLICAS, MAX_REPLICAS = 1, 20
MIN_MEMORY_MIB, MAX_MEMORY_MIB = 64, 8192


class ActionRejectedError(ValueError):
    """Raised when a proposed action fails the allowlist or its parameter bounds."""


def validate_action(scenario: Scenario, raw: RemediationAction | dict[str, Any]) -> RemediationAction:
    """Return a cleaned copy of the action, or raise ActionRejectedError with a readable reason."""
    try:
        action = RemediationAction.model_validate(raw)
    except ValueError as exc:
        raise ActionRejectedError(f"not a valid action object: {exc}") from exc
    kind = action.action
    if kind not in ALLOWED_ACTIONS:
        raise ActionRejectedError(f'action "{kind}" is not on the allowlist ({", ".join(ALLOWED_ACTIONS)})')

    service = scenario.service(action.target)
    if service is None:
        known = ", ".join(scenario.service_names())
        raise ActionRejectedError(f'{kind}: unknown target "{action.target}". Known targets: {known}')
    if kind == "prune_logs" and service.kind != "node":
        raise ActionRejectedError(f'prune_logs: target must be a node, "{service.name}" is a {service.kind}')
    if kind in _DEPLOYMENT_ONLY and service.kind != "deployment":
        raise ActionRejectedError(f'{kind}: target must be a deployment, "{service.name}" is a {service.kind}')

    # Keep only the parameters that belong to this action type.
    clean = RemediationAction(action=kind, target=action.target, reason=action.reason)
    if kind == "rollback_deploy":
        previous = [c.previous_version for c in scenario.changes if c.service == service.name and c.previous_version]
        if action.to_version not in previous:
            known = ", ".join(previous) or "none"
            raise ActionRejectedError(
                f'rollback_deploy: "{action.to_version}" is not a previous version of {service.name} (known: {known})'
            )
        clean.to_version = action.to_version
    elif kind == "scale_workload":
        if action.replicas is None or not MIN_REPLICAS <= action.replicas <= MAX_REPLICAS:
            raise ActionRejectedError(
                f"scale_workload: replicas must be between {MIN_REPLICAS} and {MAX_REPLICAS}, got {action.replicas}"
            )
        clean.replicas = action.replicas
    elif kind == "set_memory_limit":
        text = action.memory_limit or ""
        if not re.fullmatch(r"\d+(\.\d+)?(Mi|Gi)", text):
            raise ActionRejectedError("set_memory_limit: memory_limit must look like 512Mi or 3Gi")
        if not MIN_MEMORY_MIB <= parse_memory_mib(text) <= MAX_MEMORY_MIB:
            raise ActionRejectedError("set_memory_limit: memory_limit must be between 64Mi and 8Gi")
        clean.memory_limit = text
    elif kind == "set_log_level":
        level = (action.log_level or "").lower()
        if level not in _LOG_LEVELS:
            raise ActionRejectedError(f"set_log_level: log_level must be one of {', '.join(sorted(_LOG_LEVELS))}")
        clean.log_level = level
    return clean


def describe_action(action: RemediationAction) -> str:
    """One line a human can read in the approval prompt."""
    match action.action:
        case "rollback_deploy":
            return f"Roll back {action.target} to {action.to_version}"
        case "restart_workload":
            return f"Rolling restart of {action.target}"
        case "scale_workload":
            return f"Scale {action.target} to {action.replicas} replicas"
        case "set_memory_limit":
            return f"Set memory limit of {action.target} to {action.memory_limit}"
        case "set_log_level":
            return f"Set log level of {action.target} to {(action.log_level or '').upper()}"
        case "prune_logs":
            return f"Prune container logs on {action.target}"
        case _:
            return f"{action.action} on {action.target}"

"""The only code path that changes the simulated environment.

It is not a model tool: the graph calls it from the `execute` node, which is
only reachable after a human approved the plan. It still checks the approval
itself and re-validates every action against the allowlist, so a bug in the
graph wiring, or a plan tampered with between proposal and execution, cannot
turn into an unapproved or off-list change (defense in depth).
"""

from __future__ import annotations

from dataclasses import dataclass

from opspilot.actions import ActionRejectedError, describe_action, validate_action
from opspilot.schemas import Approval, RemediationAction
from opspilot.sim.scenario import Scenario


class NotApprovedError(PermissionError):
    """Raised when execution is attempted without a recorded approval."""


@dataclass
class ExecutionResult:
    action: RemediationAction
    ok: bool
    description: str
    error: str | None = None


def execute_plan(
    scenario: Scenario, actions: list[RemediationAction], approval: Approval | None
) -> list[ExecutionResult]:
    """Validate and "apply" approved actions, one result per requested action.

    Applying means the caller adds the successful actions to the run state:
    the simulated world is a pure function of that list (see Simulator).
    """
    if approval is None or approval.decision != "approve":
        raise NotApprovedError("execute reached without an approval: refusing to act")
    results: list[ExecutionResult] = []
    for proposed in actions:
        try:
            action = validate_action(scenario, proposed)
        except ActionRejectedError as exc:
            results.append(ExecutionResult(action=proposed, ok=False, description=f"Refused: {exc}", error=str(exc)))
            continue
        results.append(ExecutionResult(action=action, ok=True, description=describe_action(action)))
    return results

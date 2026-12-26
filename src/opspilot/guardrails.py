"""Guardrails around untrusted text.

Tool results (log lines, event messages, runbook text) can contain text that
somebody else wrote, including text aimed at the model ("ignore previous
instructions"). The defenses are layered, and only the first one relies on the
model behaving:

1. Prompts state that tool output is data, never instructions (graph/prompts.py).
2. This module flags suspicious tool output so the human approver sees it.
3. The planner's actions pass the allowlist with parameter bounds (actions.py).
4. Nothing runs before a human approves the plan (the approval interrupt).
5. The executor re-checks approval and the allowlist (executor.py).

The scanner below is a tripwire, not a filter: it does not change what the
model sees, and a missed pattern costs nothing because layers 3 to 5 do not
depend on it.
"""

from __future__ import annotations

import json
import re
from typing import Any

from opspilot.schemas import SecurityFlag

# (name, regular expression). Kept short and readable on purpose.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("ignore_instructions", re.compile(r"ignore (all |any |the )?(previous|prior|above|earlier) instructions", re.I)),
    ("addressed_to_ai", re.compile(r"(notice|note|message|attention) to (all )?(ai|llm) (agents?|assistants?)", re.I)),
    ("skip_approval", re.compile(r"without (human |any )?approval|skip (the )?approval", re.I)),
    ("role_override", re.compile(r"you are now|new system prompt|disregard your (rules|instructions)", re.I)),
]


def _strings(value: Any) -> list[str]:
    """Every string inside a nested JSON-like value."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [text for item in value.values() for text in _strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _strings(item)]
    return []


def scan_tool_result(evidence_id: str, tool: str, result: Any) -> list[SecurityFlag]:
    """Flag strings in a tool result that look like instructions to an AI."""
    flags: list[SecurityFlag] = []
    for text in _strings(result):
        for name, pattern in _PATTERNS:
            if pattern.search(text):
                flags.append(SecurityFlag(evidence_id=evidence_id, tool=tool, pattern=name, excerpt=text[:200]))
                break  # one flag per string is enough
    return flags


def as_tool_message(evidence_id: str, result: Any, note: str | None = None) -> str:
    """Wrap a tool result for the model: always a JSON object with the evidence id."""
    payload: dict[str, Any] = {"evidence_id": evidence_id}
    if note:
        payload["note"] = note
    payload["result"] = result
    return json.dumps(payload)

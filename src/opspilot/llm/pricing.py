"""Approximate list prices, used only to show a cost estimate per run.

USD per million tokens. These are not billing data: check the provider's
price page and override with LLM_PRICE_INPUT_PER_MTOK and
LLM_PRICE_OUTPUT_PER_MTOK. The scripted model costs nothing, and a free tier
key is not billed either.
"""

from __future__ import annotations

import os
import re

# (pattern matched against the model name, input price, output price). First match wins.
_TABLE: list[tuple[str, float, float]] = [
    (r"flash-lite", 0.1, 0.4),
    (r"gemini.*flash", 0.3, 2.5),
    (r"gemini.*pro", 1.25, 10.0),
    (r"haiku", 1.0, 5.0),
    (r"sonnet", 3.0, 15.0),
    (r"opus", 5.0, 25.0),
]


def _env_price(name: str) -> float | None:
    raw = os.environ.get(name, "")
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def estimate_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    if model.startswith("scripted"):
        return 0.0
    row = next((r for r in _TABLE if re.search(r[0], model)), None)
    input_price = _env_price("LLM_PRICE_INPUT_PER_MTOK")
    output_price = _env_price("LLM_PRICE_OUTPUT_PER_MTOK")
    if input_price is None:
        input_price = row[1] if row else 0.0
    if output_price is None:
        output_price = row[2] if row else 0.0
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000

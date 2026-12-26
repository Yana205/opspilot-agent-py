"""Observability for the service itself: JSON logs, Prometheus metrics, optional OpenTelemetry.

Metric names and labels match the TypeScript OpsPilot, so one dashboard and
one set of alert rules can watch both implementations.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from opspilot.config import Settings

# ---------------------------------------------------------------------------
# Structured logging
# ---------------------------------------------------------------------------

# Attributes every LogRecord has. Anything else was passed with `extra=` and is a field.
_STANDARD_ATTRS = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    """One JSON object per line: timestamp, level, logger, message and any extra fields."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_ATTRS:
                entry[key] = value
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def setup_logging(level: str = "INFO") -> None:
    """Send JSON logs to stderr. Safe to call more than once."""
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())


logger = logging.getLogger("opspilot")

# ---------------------------------------------------------------------------
# Prometheus metrics
# ---------------------------------------------------------------------------

REGISTRY = CollectorRegistry()

RUNS_TOTAL = Counter(
    "opspilot_runs_total", "Incident runs by provider and outcome", ["provider", "outcome"], registry=REGISTRY
)
RUNS_IN_FLIGHT = Gauge("opspilot_runs_in_flight", "Runs currently streaming", registry=REGISTRY)
RUN_DURATION = Histogram(
    "opspilot_run_duration_seconds",
    "Wall time of one streamed segment of a run (start to pause, or resume to end)",
    ["provider", "phase"],
    buckets=[0.5, 1, 2, 5, 10, 20, 40, 80, 160, 300],
    registry=REGISTRY,
)
NODE_DURATION = Histogram(
    "opspilot_node_duration_seconds",
    "Wall time per graph node",
    ["node"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 40, 80],
    registry=REGISTRY,
)
LLM_CALLS = Counter(
    "opspilot_llm_calls_total",
    "Model calls by provider, model and agent",
    ["provider", "model", "agent"],
    registry=REGISTRY,
)
LLM_TOKENS = Counter(
    "opspilot_llm_tokens_total", "Tokens by provider and direction", ["provider", "direction"], registry=REGISTRY
)
LLM_COST = Counter(
    "opspilot_llm_cost_usd_total", "Estimated model cost in USD by provider", ["provider"], registry=REGISTRY
)
LLM_RETRIES = Counter(
    "opspilot_llm_retries_total",
    "Model call retries by provider and reason",
    ["provider", "reason"],
    registry=REGISTRY,
)
TOOL_CALLS = Counter("opspilot_tool_calls_total", "Tool calls by tool name", ["tool"], registry=REGISTRY)
APPROVALS = Counter("opspilot_approvals_total", "Human approval decisions", ["decision"], registry=REGISTRY)
BLOCKED_ACTIONS = Counter(
    "opspilot_blocked_actions_total", "Remediation actions refused by the allowlist", registry=REGISTRY
)
SECURITY_FLAGS = Counter(
    "opspilot_security_flags_total",
    "Tool results flagged as containing text addressed to the model",
    ["pattern"],
    registry=REGISTRY,
)
ERRORS = Counter("opspilot_errors_total", "Errors by stage", ["stage"], registry=REGISTRY)

# ---------------------------------------------------------------------------
# OpenTelemetry (optional)
# ---------------------------------------------------------------------------

# Without setup_tracing() this tracer is a no-op, so the code can always open spans.
tracer = trace.get_tracer("opspilot")


def setup_tracing(settings: Settings) -> bool:
    """Export spans when OTEL_ENABLED=true. Returns True when tracing was switched on.

    Needs the optional dependencies: `uv sync --extra otel`.
    The OTLP exporter reads the standard OTEL_EXPORTER_OTLP_ENDPOINT variable.
    """
    if not settings.otel_enabled:
        return False
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SpanExporter

    exporter: SpanExporter
    if settings.otel_exporter == "console":
        exporter = ConsoleSpanExporter()
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        exporter = OTLPSpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "opspilot-agent-py"}))
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return True

# Architecture

How the pieces fit. For a reading order see [WALKTHROUGH.md](WALKTHROUGH.md).

## Layers

```mermaid
flowchart LR
    subgraph entry[Entry points]
        CLI[cli.py: typer + rich]
        API[api.py: FastAPI + SSE]
        EVAL[evals.py: scoring]
        MCP[mcp_server.py: stdio]
    end
    subgraph core[Agent core]
        ENG[runner.py: Engine]
        G[graph/: StateGraph, nodes, prompts]
        LLM[llm/: client, scripted model, pricing]
    end
    subgraph world[Simulated world]
        TOOLS[tools.py: read only tools]
        ACT[actions.py + executor.py: allowlist, execution]
        SIM[sim/: simulator, scenarios]
        RB[runbooks.py: BM25 search]
    end
    CLI --> ENG
    API --> ENG
    EVAL --> ENG
    ENG --> G
    G --> LLM
    G --> TOOLS
    G --> ACT
    G --> RB
    TOOLS --> SIM
    ACT --> SIM
    MCP --> TOOLS
```

Dependencies point one way: entry points know the engine, the engine knows the graph, the graph knows the model client and the tools, and the simulator knows nobody. The simulator, the allowlist and the scoring functions have no LangChain import at all, which is why they are easy to test.

| Module | Responsibility |
|---|---|
| `config.py` | One `Settings` object (pydantic-settings) read from env vars and `.env`: provider, models, retry policy, budgets, checkpointer, API options |
| `schemas.py` | Every Pydantic model: what the models must return (`Triage`, `Route`, `Plan`, `Report`, `Review`) and the records kept in the state |
| `sim/` | Scenario files loaded into Pydantic models, a seeded noise function, and `Simulator`, which answers metric, log, change and Kubernetes queries as a function of the scenario and the applied actions |
| `tools.py` | The five read only tools: argument schemas, descriptions, `run_tool` (errors come back as data) and `build_tools` (LangChain `StructuredTool`s) |
| `actions.py` | The remediation allowlist: six action types with parameter bounds, checked against the scenario's catalog |
| `executor.py` | Applies actions, and only when an approval is present and each action passes the allowlist again |
| `runbooks.py` | Loads seven markdown runbooks and ranks them with BM25, written out in under a hundred lines |
| `guardrails.py` | The tripwire scanner for text addressed to the model, and the JSON envelope tool results are sent in |
| `llm/client.py` | `LLMClient`: builds the provider models, runs every call through one retry, backoff and fallback loop, returns tokens and latency |
| `llm/mock.py` | `ScriptedChatModel`, a LangChain `BaseChatModel` that answers from a script file |
| `graph/state.py` | `RunState` and its reducers |
| `graph/prompts.py` | The system prompts and the helpers that render context blocks |
| `graph/common.py` | `NodeRun` (what a node function receives: state, emit, model calls with accounting and budget) and `node()`, the wrapper that adds events, timing, metrics and the trace entry |
| `graph/nodes.py` | The eleven node functions and the four routing functions |
| `graph/build.py` | Wires nodes and edges, picks the checkpointer, compiles |
| `runner.py` | `Engine`: start, resume, state, `run_to_completion`. Turns LangGraph stream chunks into a flat list of events |
| `api.py` | FastAPI app, `RunManager` (worker threads, event buffers), SSE |
| `cli.py` | `scenarios`, `run`, `eval`, `serve`, `mcp` |
| `evals.py` | Golden dataset loader, scoring functions, markdown table |
| `mcp_server.py` | The read only tools as an MCP server |
| `observability.py` | JSON log formatter, Prometheus registry and metrics, optional OpenTelemetry setup |

## The state

`RunState` is a `TypedDict` with `total=False`: keys appear as nodes write them.

| Key | Written by | Reducer | Content |
|---|---|---|---|
| `run_id`, `scenario_id` | the engine, at start | replace | identifiers |
| `triage` | triage | replace | severity, category, service, summary |
| `routes` | supervisor | append | one decision per supervisor turn, including whether a guard overrode it |
| `rounds` | supervisor | replace | investigation rounds started |
| `findings` | investigators | append | one summary per investigator per round |
| `evidence` | investigators, execute, verify | append | every tool result with its id, tool name and arguments |
| `security_flags` | investigators | append | tool results flagged by the scanner |
| `runbook` | runbook | replace | the chosen runbook and the candidates |
| `plan` | planner | replace | valid actions, blocked actions with the reason, risk, rollback plan |
| `approval` | approval | replace | decision and note |
| `applied_actions` | execute only | append | actions that were really executed |
| `verification` | verify | replace | health checks and the overall result |
| `report`, `report_markdown`, `report_attempts` | reporter | replace | the structured report and its rendering |
| `review` | reviewer | replace | approval, citation issues, model feedback |
| `trace` | the `node()` wrapper | append | one span per node execution |

Two rules keep this manageable:

1. **Only plain data goes in.** Nodes validate with Pydantic and store `model_dump()`. The SQLite checkpointer can serialise it without custom code.
2. **The simulated world is derived, never stored.** `Simulator(scenario, applied_actions)` is rebuilt whenever a node needs it. The only way to change the world is to append to `applied_actions`, and only `execute` does that. This is what makes "nothing changed before approval" a statement about one list.

## How a node is built

A node function takes a `NodeRun` and returns the state keys to update:

```python
def triage(run: NodeRun) -> Json:
    messages = [SystemMessage(TRIAGE_SYSTEM), HumanMessage(f"Classify this alert.\n\n{alert_block(run.scenario)}")]
    result = run.structured(Triage, messages)
    run.emit("triage", triage=result.model_dump())
    return {"triage": result.model_dump()}
```

`node("triage", triage, deps)` wraps it for the graph. The wrapper emits `node_start` and `node_end`, measures the duration, records Prometheus metrics, opens an OpenTelemetry span, and appends a `NodeSpan` to `trace`. `run.structured` and `run.chat` check the model call budget, call `LLMClient`, and add tokens, cost and the answering model to the span. Node functions therefore contain only the logic of their step.

Dependencies (`Settings` and the `LLMClient`) are passed in a small `Deps` dataclass when the graph is built. Tests build a graph with a different script or different limits by passing different `Deps`. There are no globals to patch.

## Routing

| After | Function | Returns |
|---|---|---|
| supervisor | `route_after_supervisor` | a list of investigator node names (parallel fan out), or `"runbook"`, or `"reporter"` |
| planner | `route_after_planner` | `"approval"` when at least one action passed the allowlist, else `"reporter"` |
| approval | `route_after_approval` | `"execute"` only for an explicit approve, else `"reporter"` |
| reviewer | `route_after_review` | `"reporter"` for one more draft, or `END` |

The supervisor's decision passes through `apply_route_guards` before it is stored: round one must investigate with both investigators, and when the investigation budget is used up the decision becomes `remediate`. The override is recorded in the route, so it shows in the stream and in the state.

Loops and what bounds them:

| Loop | Bound (setting) | Default |
|---|---|---|
| supervisor to investigators and back | `MAX_INVESTIGATION_ROUNDS` | 2 |
| model turns inside one investigator | `MAX_INVESTIGATOR_TURNS` | 4 |
| tool calls inside one investigator round | `MAX_TOOL_CALLS_PER_ROUND` | 8 |
| planner repair after a refused plan | fixed | 1 |
| structured output repair | fixed | 1 |
| reporter and reviewer | `MAX_REPORT_ATTEMPTS` | 2 |
| all model calls in a run | `MAX_LLM_CALLS` | 40 |
| graph steps | `recursion_limit` | 40 |

## Run lifecycle

```mermaid
sequenceDiagram
    participant C as Client (CLI, API, eval)
    participant E as Engine
    participant G as Graph + checkpointer
    C->>E: start(scenario_id, run_id)
    E->>G: stream(initial state, thread_id = run_id)
    G-->>E: custom events, tokens, updates
    E-->>C: run_started ... plan, interrupt
    Note over G: approval node called interrupt(): state is checkpointed, the stream ends
    C->>E: resume(run_id, "approve" or "reject")
    E->>G: stream(Command(resume=decision), same thread_id)
    Note over G: the approval node runs again from its start, interrupt() now returns the decision
    G-->>E: approval, action, verification, report, review
    E-->>C: ... run_completed (outcome)
```

Points worth knowing:

- The checkpointer stores the state after every graph step under the `thread_id`. Resuming needs only the run id, which is why a second process with the same SQLite file can continue a run.
- On resume LangGraph re-executes the interrupted node from the top. The approval node therefore does nothing with side effects before `interrupt()`.
- `outcome_of(state)` derives the outcome from the state (approval decision, verification), not from what the report text claims: `resolved`, `unresolved`, `declined`, `closed`. A run that raised is `failed`.

## The event stream

`Engine` asks LangGraph for three stream modes and flattens them into dict events, each stamped with `seq` and `ts`:

| Source | Events |
|---|---|
| engine | `run_started`, `run_resumed`, `interrupt`, `run_completed`, `error` |
| `custom` mode (written by nodes with `get_stream_writer()`) | `node_start`, `node_end`, `triage`, `route`, `tool_call`, `tool_result`, `security_flag`, `finding`, `runbook`, `plan`, `approval`, `action`, `verification`, `report`, `review`, `llm_end`, `llm_retry` |
| `messages` mode | `token` (text chunks of the investigators' findings) |
| `updates` mode | used to detect the interrupt |

The CLI renders these events with rich. The API stores them per run and replays them over SSE (`id:` is the sequence number, so `Last-Event-ID` reconnects work). The eval harness reads the same list. One stream, three consumers.

## The model client

```mermaid
flowchart TD
    call[chat or structured] --> avail{model resting?}
    avail -- yes --> next[next model in the chain]
    avail -- no --> invoke[invoke]
    invoke -- ok --> done[result: message, tokens, latency, model]
    invoke -- "not retryable (400, 401, 404)" --> next
    invoke -- "retryable (429, 5xx, timeout)" --> hint{"provider hint 'retry in N s'?"}
    hint -- "N too long (daily quota)" --> rest[rest this model] --> next
    hint -- "short N" --> waitn[sleep N] --> invoke
    hint -- none --> backoff["sleep base * 2^attempt + jitter"] --> invoke
    next -- "chain used up" --> fail[LLMError, keys scrubbed]
```

LangChain's provider packages raise shared exception types with an `is_retryable` flag, so the loop does not need provider specific code. The SDK's own retry is off (`max_retries=1`) so that every retry is visible as an `llm_retry` event, a log line and `opspilot_llm_retries_total`.

## Observability

- **Logs**: one JSON object per line on stderr, with `run_id`, node name, durations and token counts as fields.
- **Metrics** (`GET /metrics`): `opspilot_runs_total{provider,outcome}`, `opspilot_runs_in_flight`, `opspilot_run_duration_seconds{provider,phase}`, `opspilot_node_duration_seconds{node}`, `opspilot_llm_calls_total{provider,model,agent}`, `opspilot_llm_tokens_total{provider,direction}`, `opspilot_llm_cost_usd_total`, `opspilot_llm_retries_total`, `opspilot_tool_calls_total{tool}`, `opspilot_approvals_total{decision}`, `opspilot_blocked_actions_total`, `opspilot_security_flags_total{pattern}`, `opspilot_errors_total{stage}`. Names match the TypeScript app where both have the metric, so one dashboard serves both.
- **Trace**: `state["trace"]` holds a span per node execution (duration, model calls, tokens, estimated cost, tool calls, answering models). It is in the API response and printed by the CLI.
- **OpenTelemetry**: `OTEL_ENABLED=true` (after `uv sync --extra otel`) exports a span per node and per model call, to OTLP or to the console. Off by default: the tracer is a no-op.

## Deployment shape

One container, one process, port 8000. Probes: `/healthz` (process is alive, never calls a model) and `/readyz` (scenarios load and the checkpointer answers). State lives in the checkpointer: memory for a demo, SQLite on a volume for restarts. For several replicas the next step is a shared checkpointer and event store: see the README limitations.

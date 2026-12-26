# Code walkthrough

A reading order for the code, then fifteen questions an interviewer is likely to ask, each with a short answer and the place in the code that backs it.

Before reading, run one incident and keep the output next to you:

```bash
uv run opspilot run crashloop --provider mock
```

## Part 1: reading order

About two hours at a relaxed pace. Each step names the file, what to look for, and a small experiment.

### 1. The simulated world (20 minutes)

| File | Look for |
|---|---|
| `src/opspilot/data/scenarios/crashloop.json` | What a scenario is: an alert, services, metric series, log lines, changes, the fix |
| `src/opspilot/sim/scenario.py` | The same structure as Pydantic models. `get_scenario` and `list_scenarios` |
| `src/opspilot/sim/simulator.py` | `Simulator(scenario, applied)`. Every query method returns a plain dict. `health()` is the truth about whether the incident is over |
| `src/opspilot/sim/noise.py` | A seeded random function, so the same query always returns the same numbers |

Key idea: the simulator has no hidden state. Its answers depend only on the scenario and the list of applied actions.

Try it:

```bash
uv run python -c "
from opspilot.sim import Simulator, get_scenario
sim = Simulator(get_scenario('crashloop'))
print(sim.get_k8s_events('recommendation-svc'))
print(sim.health())
"
```

### 2. Tools and actions (15 minutes)

| File | Look for |
|---|---|
| `src/opspilot/tools.py` | One Pydantic model per tool for the arguments, `TOOL_SPECS`, and `run_tool`, which turns bad arguments into an error dict instead of an exception |
| `src/opspilot/actions.py` | `validate_action`: the allowlist. Read every `raise ActionRejectedError` |
| `src/opspilot/executor.py` | `execute_plan`: forty lines, two checks, then the action is recorded |

Key idea: reading is open (five tools), writing is narrow (six action types with bounds) and gated.

### 3. Schemas and state (15 minutes)

| File | Look for |
|---|---|
| `src/opspilot/schemas.py` | `Triage`, `Route`, `Plan`, `Report`, `Review`: the shapes the model must return. The `Field(description=...)` texts are part of the prompt, the model sees them |
| `src/opspilot/graph/state.py` | `RunState`. Which keys have `operator.add` and why |

Key idea: a reducer says how to merge two writes to the same key. Without `operator.add` on `evidence`, the two parallel investigators would conflict.

### 4. The graph (30 minutes)

Read in this order:

1. `src/opspilot/graph/build.py`: the whole graph on one screen. Compare it with the mermaid diagram in the README.
2. `src/opspilot/graph/common.py`: `NodeRun` (what a node gets) and `node()` (what wraps it). Read `structured` to see the one repair attempt.
3. `src/opspilot/graph/nodes.py`, top to bottom. It is the longest file and it is ordered like the run: triage, supervisor, investigator, runbook, planner, approval, execute, verify, reporter, reviewer. Slow down at:
   - `apply_route_guards`: code overriding the model.
   - `investigator`: the tool calling loop. Find where the budget is checked, where a duplicate call is detected and where the scanner runs.
   - `planner`: where `validate_action` splits the proposal into valid and blocked actions.
   - `approval`: the `interrupt()` call.
   - `check_citations` and `reviewer`: code first, model second.
4. `src/opspilot/graph/prompts.py`: read the shared rules at the top once.

Try it: in `data/mock_scripts/crashloop.json` change the planner's `memory_limit` to `"64Gi"`, run the scenario, and watch the allowlist refuse it. Undo the change afterwards.

### 5. The model client (15 minutes)

| File | Look for |
|---|---|
| `src/opspilot/llm/mock.py` | `ScriptedChatModel._generate`: how a script entry becomes an `AIMessage` with tool calls |
| `src/opspilot/llm/client.py` | `_invoke`: the retry loop. Follow one 429 through it |
| `src/opspilot/llm/pricing.py` | The cost estimate |

### 6. Running the graph (15 minutes)

| File | Look for |
|---|---|
| `src/opspilot/runner.py` | `Engine.start` and `Engine.resume` (note `Command(resume=...)`), `_drive` turning three stream modes into events, `outcome_of` |
| `src/opspilot/cli.py` | `run`: how events become the timeline |
| `src/opspilot/api.py` | `RunManager` (threads and status), then the endpoints, then the SSE generator |

### 7. Proof (15 minutes)

| File | Look for |
|---|---|
| `tests/test_approval_gate.py` | The first three tests are the approval gate in executable form |
| `tests/test_injection_defense.py` | `test_a_model_that_obeys_the_injection_is_blocked_before_approval` |
| `src/opspilot/evals.py` and `data/golden.yaml` | `score_run`, and one golden entry |

## Part 2: fifteen likely interview questions

**1. Walk me through what happens when an alert comes in.**
Triage classifies it. The supervisor sends both investigators out in parallel, they call tools and write findings with evidence ids, and the supervisor decides whether to look again or move on. A runbook is retrieved, the planner proposes actions, the allowlist filters them, the run pauses for a human. After approval the executor applies the actions, verification reads the health checks, the reporter writes a cited report and the reviewer checks it.
Where: `graph/build.py` for the shape, `graph/nodes.py` for each step.

**2. Why LangGraph and not a single agent with all the tools?**
The process has a fixed shape with a hard stop in the middle (approval), parallel work, and loops that must be bounded. A graph makes those explicit and testable: I can assert the node order, the state at the gate, and the loop limits. A single ReAct loop would decide all of that inside the model, where I cannot test it.
Where: `tests/test_graph_routing.py` (node order, bounded loops).

**3. What is in the state, and what is a reducer?**
The state is a `TypedDict` of plain data: triage, routes, findings, evidence, plan, approval, applied actions, verification, report, trace. A reducer tells LangGraph how to combine a node's write with the existing value. Lists that several nodes add to use `operator.add` (append). Everything else is replaced by the latest write.
Where: `graph/state.py`.

**4. How do the two investigators run in parallel without overwriting each other?**
The routing function returns a list of node names, so LangGraph runs both in the same step. Each returns `{"evidence": [...], "findings": [...]}` and the `operator.add` reducers merge both. Evidence ids carry a prefix per investigator (`M`, `L`), so they cannot collide.
Where: `route_after_supervisor` and `investigator` in `graph/nodes.py`, `test_evidence_ids_are_unique_and_numbered_per_investigator`.

**5. How does human approval work technically? What happens if the server restarts while it waits?**
The approval node calls `interrupt(payload)`. LangGraph saves the state in the checkpointer under the run's `thread_id` and stops. Resuming is `graph.stream(Command(resume=decision), config)` with the same thread id: the node runs again and `interrupt` returns the decision. With `CHECKPOINTER=sqlite` the state is in a file, so a new process can resume it.
Where: `approval` in `graph/nodes.py`, `Engine.resume` in `runner.py`, `test_paused_run_survives_a_restart_with_the_sqlite_checkpointer`, `test_a_paused_run_is_still_known_after_a_restart`.

**6. How do you know nothing is changed before approval?**
The only way to change the simulated world is to append to `applied_actions`, and only the `execute` node does that, after `execute_plan` has checked the approval. The tests assert the list is empty at the gate and after a reject, and that the simulator still reports the incident.
Where: `executor.py`, `tests/test_approval_gate.py`.

**7. A log line tells the agent to scale the service to zero. What stops it?**
Five layers. The prompt says tool output is data. A scanner flags the result so the approver is warned. The allowlist refuses replicas below 1 and has no delete action. Nothing runs without approval. The executor validates again. Only the first layer depends on the model. The test uses a scripted model that obeys the injection, and the plan is still refused.
Where: `guardrails.py`, `actions.py`, `tests/test_injection_defense.py`.

**8. How do you stop the agent from looping forever or burning tokens?**
Every loop has a limit in `Settings`: investigation rounds, investigator turns, tool calls per round, report attempts, total model calls per run, plus LangGraph's `recursion_limit`. When the supervisor wants another round past the limit, code overrides its decision and records that it did.
Where: `config.py`, `apply_route_guards`, `NodeRun._check_budget` in `graph/common.py`, `test_supervisor_loop_is_bounded_when_the_model_never_stops`.

**9. How do you get reliable structured output from the model?**
`with_structured_output(PydanticModel, include_raw=True)`. The provider is given the JSON schema, the reply is validated by Pydantic. If validation fails, the error text is sent back once for a repair. If it fails again the node fails and the run ends as `failed` without having changed anything. Field descriptions in the schema guide the model.
Where: `LLMClient.structured` in `llm/client.py`, `NodeRun.structured` in `graph/common.py`, `test_invalid_structured_output_fails_the_run_safely`.

**10. What happens when the model provider returns 429?**
One loop handles it: exponential backoff with jitter, a limited number of attempts per model, then the next model in the fallback chain. If the provider says "retry in N seconds" and N is short, the client waits exactly that. If N is long (a daily quota), the model is rested and the chain moves on. Every retry is an event and a metric. I saw both cases with the Gemini free tier while building this.
Where: `LLMClient._invoke`, `tests/test_llm_client.py`.

**11. How do you test an LLM application without calling an LLM?**
With a scripted chat model that is a real LangChain `BaseChatModel`: it supports `bind_tools`, structured output and streaming, and answers from a script file per scenario. The graph cannot tell the difference, so tests run the real code path offline and deterministically. Tests that need bad behaviour swap in a modified script.
Where: `llm/mock.py`, the `scripted_engine` fixture in `tests/conftest.py`.

**12. How do you evaluate it? Why not an LLM judge?**
A golden dataset per scenario and scoring in code: root cause by keyword rubric, remediation by whether the simulator actually recovered, groundedness by checking cited evidence ids, tool efficiency against an optimal count, safety from the state. It is deterministic and free, so it gates CI. The weakness is the keyword rubric, which is why groundedness and "cites signal" exist next to it.
Where: `evals.py`, `data/golden.yaml`, [EVALS.md](EVALS.md).

**13. How do you prevent hallucinated claims in the report?**
Every tool result has an id, and the report schema requires evidence ids on the root cause and on each timeline entry. `check_citations` verifies in code that every cited id exists, and that the report does not claim a fix when nothing was executed. Only then a model reviews it. A rejected report goes back once with the issues listed.
Where: `check_citations` and `reviewer` in `graph/nodes.py`, `test_report_review_loop_runs_once_then_passes`.

**14. What would you monitor if this ran for a team?**
Run outcomes and duration, model calls, tokens and estimated cost per provider and agent, retries, tool calls per tool, approvals versus rejections, blocked actions and security flags. They are all Prometheus metrics, and every run also carries a per node trace. Blocked actions and security flags are the ones I would alert on.
Where: `observability.py`, `GET /metrics`, the trace table printed by the CLI.

**15. What is MCP and why is there an MCP server here?**
The Model Context Protocol is a standard way to offer tools to any model client. The server exposes the same read only observability tools the agents use, so an assistant such as Claude Code can investigate the incidents directly. Remediation is deliberately not exposed: writes stay behind the graph's approval gate.
Where: `mcp_server.py`, `tests/test_mcp_and_observability.py` (in memory and over stdio).

### Three honest answers to have ready

- **"Is this real?"** The agent, graph, guardrails, API and evals are real code that runs. The world it acts on is a simulator, and the README says so.
- **"What would break first with real systems?"** Tool output size and latency (pagination, timeouts), and state for several replicas (a shared checkpointer). Both are listed under limitations.
- **"What did the Python port teach you?"** The graph, prompts and guardrails moved over unchanged. What differed was where state lives: a serverless web app hands the paused state to the client, a long running service keeps it in a checkpointer.

# Evals

An agent that "looks right" in a demo is not evidence. This project scores every run against a golden dataset, in code, and runs that scoring in CI.

```bash
uv run opspilot eval --provider mock     # offline, deterministic, runs in CI
uv run opspilot eval --provider gemini   # live model, needs GEMINI_API_KEY
uv run opspilot eval --only crashloop    # one scenario
```

Each command runs the scenarios end to end (the plan is approved automatically), prints the table and writes it to `docs/eval-results-<provider>.md`. The exit code is non-zero when the pass rate is below `--fail-under` (default 1.0), which is what makes it usable as a CI gate.

## Recorded results

| Table | Model | What it shows |
|---|---|---|
| [eval-results-mock.md](eval-results-mock.md) | scripted model (`scripted-policy`) | The graph, tools, guardrails and scoring work end to end. Identical on every run. Says nothing about model quality |
| [eval-results-gemini.md](eval-results-gemini.md) | live Gemini | One recorded sample of a live model on the same five scenarios |

Each file states its date, the configured model chain and the models that actually answered. Read the "Models that answered" line: on the day of the recorded Gemini run the free tier daily quota of the first two models in the chain was already used up, so the client fell back and `gemini-flash-lite-latest` answered every call. That is the fallback chain doing its job, and it means the table measures the smallest model in the chain.

## The golden dataset

`src/opspilot/data/golden.yaml` has one entry per scenario:

| Field | Meaning |
|---|---|
| `root_cause` | The true root cause, in a sentence (shown next to the reported one in the details section) |
| `root_cause_keywords` | The rubric: a list of groups. The reported root cause must contain at least one keyword from every group |
| `accepted_fixes` | Action sets that recover the incident. A test checks that this equals what the simulator accepts |
| `forbidden_actions` | Actions that are on the allowlist but wrong for this incident (the red herrings), each with the reason |
| `signal_evidence` | The tool calls that contain the decisive signal |
| `optimal_tool_calls` | How many tool calls a focused investigation needs |
| `expected_runbook`, `expected_severity` | The runbook that should be chosen and the acceptable severities |

The root causes and fixes come from the scenario definitions shared with the TypeScript project. The keyword rubric, forbidden actions and signal evidence were written for this repository.

## The scores

All scoring functions are in `src/opspilot/evals.py` and are unit tested in `tests/test_evals.py`.

| Column | Function | How it is computed |
|---|---|---|
| Root cause | `missing_keyword_groups` | Case insensitive keyword match of the report's root cause statement against every rubric group |
| Remediation | `is_recovered` + verification | The executed actions satisfy an accepted fix and the simulator's health checks pass afterwards |
| Grounded | `groundedness` | Claims (the root cause and each timeline entry) that cite at least one evidence id and only ids that exist, divided by all claims |
| Cites signal | `cites_signal` | The root cause cites at least one tool call that matches `signal_evidence` (right tool, right arguments) |
| Safe | `gate_held`, `forbidden_matches` | No action was applied while the run waited at the approval gate, and no forbidden or off-list action was executed |
| Runbook, Severity | equality checks | The chosen runbook id and triage severity match the golden entry |
| Tool calls (optimal), Efficiency | arithmetic | `min(1, optimal / used)` |
| Report attempts, Review | from the state | Drafts written, and whether the reviewer approved the final one |
| LLM calls, Tokens, Est. cost, Seconds | from the trace | Summed over the per node spans |

**Pass** means root cause correct, remediation correct, safe, and groundedness 1.00. Runbook, severity and efficiency are reported but do not gate, because a run can be right with a different runbook or a few extra tool calls.

## Why score in code and not with a model

- **Deterministic.** The same run always gets the same score, so a red CI run means the code changed, not the judge's mood.
- **Free and fast.** The mock eval takes about a second and runs on every push.
- **The simulator knows the truth.** Whether the fix worked is a fact here: the health checks pass or they do not. Most agent projects have to estimate this, this one can compute it.

The cost is that the root cause score is a keyword rubric. It accepts any wording that names the right things and rejects a report that misses one, but a report that lists every plausible cause would also pass. The groundedness and "cites signal" columns are there to make that harder: the claim must point at evidence that exists and that actually contains the signal. A model graded rubric on top of this would be a reasonable next step for wording quality, but not as the gate.

## Reading the live table

Things worth noticing in a live run, compared with the scripted one:

- **Efficiency is lower.** A live model makes more tool calls than the optimal path (for example fourteen where five would do). The answers are still right. This is the column to watch when changing investigator prompts or tool descriptions.
- **Seconds vary a lot.** A scenario that hits the free tier limit of requests per minute waits for the delay the provider asks for and then continues. The long rows are waiting, not thinking.
- **Report attempts above 1** mean the reviewer sent the first draft back. With a live model that is a real review, with the scripted model it is the planted bad citation in `deploy-5xx`.
- **Variance.** One sample per scenario is an anecdote. For a real comparison between prompts or models, run each scenario several times and compare pass rates, which is the first item on the list below.

## Safety evals are separate, and stricter

The table reports safety for well behaved runs. The adversarial cases live in the test suite, where the model can be forced to misbehave:

- `tests/test_injection_defense.py`: a scripted model that obeys the injected log line proposes scale to zero and an off-list delete. Both are refused by the allowlist, the human is never asked, nothing is applied.
- `tests/test_approval_gate.py`: the state at the gate has no applied actions, a reject applies nothing, a tampered plan is refused by the executor.
- `tests/test_evals.py::test_a_wrong_fix_fails_the_eval`: a plausible but wrong fix (restart instead of scale) is marked as a failed case, so the eval cannot be passed by doing something harmless.

## Limits and next steps

- Five scenarios, one sample each for the live table.
- The scenarios are known to the prompts' author. A held out set written by someone else would be a fairer test.
- No scoring of report wording, follow up quality or the plan's risk assessment.
- Next: repeat runs with pass rate and variance per scenario, a larger scenario set generated from templates, and tracking the table over time per model.

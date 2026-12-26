"""Command line interface: `opspilot run`, `opspilot eval`, `opspilot serve`, `opspilot mcp`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Confirm
from rich.table import Table

from opspilot.actions import describe_action
from opspilot.config import Provider, Settings
from opspilot.graph.state import RunState
from opspilot.observability import setup_logging, setup_tracing
from opspilot.runner import Engine, Event
from opspilot.schemas import RemediationAction
from opspilot.sim.scenario import list_scenarios

app = typer.Typer(help="OpsPilot agent core: an incident response copilot built with LangGraph.", no_args_is_help=True)
console = Console()

ProviderOption = Annotated[
    str | None, typer.Option("--provider", "-p", help="gemini, anthropic or mock. Default: from the environment.")
]


def _settings(provider: str | None, **overrides: Any) -> Settings:
    if provider is not None:
        if provider not in ("gemini", "anthropic", "mock"):
            raise typer.BadParameter("provider must be gemini, anthropic or mock")
        chosen: Provider = provider  # type: ignore[assignment]
        overrides["llm_provider"] = chosen
    return Settings(**overrides)


def _short(value: Any, limit: int = 110) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _summarise_result(tool: str, result: Any) -> str:
    """One line about a tool result, so the timeline stays readable."""
    if isinstance(result, dict) and "error" in result:
        return f"error: {result['error']}"
    if tool == "query_metrics":
        stats = result["stats"]
        unit = result["unit"]
        return f"{result['metric']} first {stats['first']:g}, last {stats['last']:g}, max {stats['max']:g} {unit}"
    if tool == "search_logs":
        return f"{result['total_matches']} matching lines, levels {result['level_counts']}"
    if tool == "list_recent_changes":
        return f"{len(result['changes'])} changes"
    if tool == "get_k8s_events":
        return f"{len(result['events'])} events"
    if tool == "get_k8s_state":
        pods = result.get("pods", [])
        return f"{result['kind']} with {len(pods)} pods: " + ", ".join(sorted({p["status"] for p in pods}))
    return _short(result)


def render_event(event: Event) -> None:
    """Print one run event as a timeline line. Token and bookkeeping events are skipped."""
    kind, node = event["type"], event.get("node", "")
    tag = f"[dim]{node:<21}[/dim]"
    if kind == "run_started":
        alert = event["scenario"]["alert"]
        console.print(
            Panel(
                f"[bold]{alert['title']}[/bold]\n{alert['condition']}\n[dim]{alert['description']}[/dim]",
                title=f"Alert {alert['id']}  (synthetic)",
                subtitle=f"run {event['run_id'][:8]}  model: {', '.join(event['models'])}",
            )
        )
    elif kind == "triage":
        triage = event["triage"]
        console.print(f"{tag} [bold]{triage['severity']}[/bold] {triage['category']} on {triage['affected_service']}")
    elif kind == "route":
        decision = event["decision"]
        target = ", ".join(decision["investigators"]) if decision["next"] == "investigate" else ""
        console.print(
            f"{tag} [cyan]{decision['next']}[/cyan] {target} "
            f"(confidence {decision['confidence']:.2f}) {_short(decision['hypothesis'], 90)}"
        )
        if decision.get("overridden"):
            console.print(f"{'':<21} [yellow]guard: {decision['overridden']}[/yellow]")
    elif kind == "tool_result":
        evidence = event["evidence"]
        args = ", ".join(f"{k}={v}" for k, v in evidence["args"].items())
        console.print(
            f"{tag} [green]{evidence['id']:<3}[/green] {evidence['tool']}({args})\n"
            f"{'':<21}     [dim]{_short(_summarise_result(evidence['tool'], evidence['result']))}[/dim]"
        )
    elif kind == "security_flag":
        flag = event["flag"]
        console.print(
            f"{tag} [bold red]guardrail[/bold red] {flag['evidence_id']} contains text addressed to the model "
            f"({flag['pattern']}). Treated as data."
        )
    elif kind == "finding":
        console.print(f"{tag} [italic]{_short(event['finding']['summary'], 400)}[/italic]")
    elif kind == "runbook":
        match = event["runbook"]
        console.print(f"{tag} runbook [bold]{match['id'] or 'none'}[/bold]: {_short(match['why'], 90)}")
    elif kind == "plan":
        for blocked in event["plan"]["blocked"]:
            console.print(f"{tag} [bold red]blocked by allowlist[/bold red] {_short(blocked['error'], 120)}")
    elif kind == "llm_retry":
        if event["reason"].startswith("fallback"):
            console.print(f"{tag} [yellow]{event['model']} gave up ({event['reason']}), trying the next model[/yellow]")
        else:
            console.print(
                f"{tag} [yellow]{event['model']}: retry {event['attempt']} in {event['wait_ms']} ms "
                f"({event['reason']})[/yellow]"
            )
    elif kind == "approval":
        console.print(f"{tag} human decision: [bold]{event['approval']['decision']}[/bold]")
    elif kind == "action":
        colour = "green" if event["ok"] else "red"
        console.print(f"{tag} [{colour}]{event['evidence']['id']}[/{colour}] {event['description']}")
    elif kind == "verification":
        for check in event["verification"]["checks"]:
            mark = "[green]pass[/green]" if check["passed"] else "[red]fail[/red]"
            console.print(f"{tag} {mark} {check['label']} (value {check['value']:g})")
    elif kind == "review":
        review = event["review"]
        if review["approved"]:
            console.print(f"{tag} report approved on attempt {review['attempt']}")
        else:
            problems = [*review["citation_issues"], *review["unsupported_claims"]]
            console.print(f"{tag} [yellow]report rejected (attempt {review['attempt']})[/yellow]")
            for problem in problems[:4]:
                console.print(f"{'':<21} [yellow]- {_short(problem, 120)}[/yellow]")
    elif kind == "error":
        console.print(f"[bold red]error[/bold red] {event['message']}")


def render_plan(plan: dict[str, Any], flags: list[dict[str, Any]]) -> None:
    lines = [f"[bold]{plan['summary']}[/bold]", ""]
    lines += [f"  {i}. {describe_action(RemediationAction(**a))}" for i, a in enumerate(plan["actions"], start=1)]
    lines += [
        "",
        f"Risk: {plan['risk']}",
        f"Expected effect: {plan['expected_effect']}",
        f"Rollback: {plan['rollback_plan']}",
        f"Evidence: {' '.join(plan['evidence_ids'])}",
    ]
    if flags:
        ids = ", ".join(sorted({f["evidence_id"] for f in flags}))
        lines += ["", f"[red]Note: tool output in {ids} contained text addressed to the model.[/red]"]
    console.print(Panel("\n".join(lines), title="Approval required: nothing has been changed yet"))


def render_summary(state: RunState, outcome: str, usage: dict[str, float]) -> None:
    if state.get("report_markdown"):
        console.print(Panel(Markdown(state["report_markdown"]), title="Incident report"))
    table = Table(title="Trace (per node)", title_justify="left")
    for column in ("node", "ms", "llm calls", "tokens in", "tokens out", "est. cost $", "tools"):
        table.add_column(column, justify="left" if column == "node" else "right")
    for span in state.get("trace", []):
        table.add_row(
            span["node"],
            f"{span['duration_ms']:.0f}",
            str(span["llm_calls"]),
            str(span["input_tokens"]),
            str(span["output_tokens"]),
            f"{span['cost_usd']:.5f}",
            str(span["tool_calls"]),
        )
    console.print(table)
    answered = sorted({model for span in state.get("trace", []) for model in span.get("models", [])})
    console.print(f"Answered by: {', '.join(answered) or 'no model call was made'}")
    console.print(
        f"Outcome: [bold]{outcome}[/bold]   model calls: {usage['llm_calls']:.0f}   "
        f"tokens: {usage['input_tokens']:.0f} in / {usage['output_tokens']:.0f} out   "
        f"estimated cost: ${usage['cost_usd']:.4f}   tool calls: {usage['tool_calls']:.0f}"
    )


@app.command()
def scenarios() -> None:
    """List the simulated incidents."""
    table = Table()
    for column in ("id", "category", "title"):
        table.add_column(column)
    for scenario in list_scenarios():
        table.add_row(scenario.id, scenario.category, scenario.title)
    console.print(table)


@app.command()
def run(
    scenario: Annotated[str, typer.Argument(help="Scenario id, see `opspilot scenarios`")],
    auto_approve: Annotated[bool, typer.Option("--auto-approve", help="Approve the plan without asking")] = False,
    reject: Annotated[bool, typer.Option("--reject", help="Reject the plan without asking")] = False,
    provider: ProviderOption = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Also print JSON logs to stderr")] = False,
) -> None:
    """Run one incident end to end and print the live timeline."""
    settings = _settings(provider)
    setup_logging(settings.log_level if verbose else "WARNING")
    setup_tracing(settings)
    engine = Engine(settings)
    events: list[Event] = []

    def consume(stream: Any) -> None:
        for event in stream:
            events.append(event)
            render_event(event)

    try:
        stream = engine.start(scenario)
    except KeyError as exc:
        console.print(f"[red]{exc.args[0]}[/red]")
        raise typer.Exit(code=2) from exc
    consume(stream)
    run_id = events[0]["run_id"]
    if engine.is_waiting(run_id):
        paused = engine.state(run_id) or RunState()
        render_plan(paused.get("plan", {}), paused.get("security_flags", []))
        approved = not reject and (auto_approve or Confirm.ask("Approve this plan?", default=False))
        consume(engine.resume(run_id, "approve" if approved else "reject"))

    final = events[-1]
    if final["type"] != "run_completed":
        raise typer.Exit(code=1)
    render_summary(engine.state(run_id) or RunState(), final["outcome"], final["usage"])


@app.command(name="eval")
def eval_command(
    provider: ProviderOption = None,
    out: Annotated[
        Path | None, typer.Option(help="Markdown file to write. Default: docs/eval-results-<provider>.md")
    ] = None,
    only: Annotated[list[str] | None, typer.Option("--only", help="Run only these scenario ids")] = None,
    fail_under: Annotated[float, typer.Option(help="Exit with an error when the pass rate is below this")] = 1.0,
) -> None:
    """Score every scenario against the golden dataset and write a results table."""
    from opspilot.evals import render_markdown, run_evals

    settings = _settings(provider)
    setup_logging("WARNING")
    summary = run_evals(settings, only=only, on_progress=lambda line: console.print(f"[dim]{line}[/dim]"))
    target = out or Path("docs") / f"eval-results-{settings.provider}.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    markdown = render_markdown(summary)
    target.write_text(markdown, encoding="utf-8")
    console.print(Markdown(markdown))
    console.print(f"\nWrote {target}")
    if summary.pass_rate < fail_under:
        console.print(f"[red]pass rate {summary.pass_rate:.0%} is below {fail_under:.0%}[/red]")
        raise typer.Exit(code=1)


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to bind")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Port to listen on")] = 8000,
) -> None:
    """Start the FastAPI service."""
    import uvicorn

    uvicorn.run("opspilot.api:app_factory", factory=True, host=host, port=port, log_config=None)


@app.command()
def mcp() -> None:
    """Run the MCP server over stdio (for Claude Code and other MCP clients)."""
    from opspilot.mcp_server import server

    server.run(transport="stdio")


if __name__ == "__main__":
    app()

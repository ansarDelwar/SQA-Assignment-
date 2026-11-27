from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from dotenv import load_dotenv
from pydantic import ValidationError
from rich.console import Console

from .client import ApiClient
from .reporting import ReportSchemaError, ReportWriter, exit_code
from .runner import execute
from .schema import SchemaExplorer

app = typer.Typer(no_args_is_help=True, help="Evidence-driven QA agent for Purchase-to-Pay APIs.")
console = Console()


@app.command()
def discover(
    base_url: Annotated[str, typer.Option(help="P2P API origin.")] = "http://localhost:8000",
    timeout: Annotated[float, typer.Option(min=0.1)] = 10.0,
    max_actions: Annotated[int, typer.Option(min=1)] = 100,
    allow_nonlocal: Annotated[bool, typer.Option()] = False,
    verbose: Annotated[bool, typer.Option()] = False,
) -> None:
    """Discover OpenAPI operations and safe seed data without mutating the API."""
    load_dotenv()
    try:
        with ApiClient(base_url, timeout=timeout, max_actions=max_actions, allow_nonlocal=allow_nonlocal) as client:
            explorer = SchemaExplorer(client)
            report = explorer.discover()
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--base-url") from exc
    payload = report.model_dump(mode="json")
    if not verbose:
        payload.pop("inspected_for_sku", None)
    console.print_json(json.dumps(payload))


@app.command("run")
def run_command(
    base_url: Annotated[str, typer.Option(help="P2P API origin.")] = "http://localhost:8000",
    mode: Annotated[str, typer.Option(help="happy, adversarial, stress, or all")] = "all",
    report: Annotated[Path, typer.Option(help="JSON report path.")] = Path("reports/qa-report.json"),
    html_report: Annotated[Path | None, typer.Option(help="Optional standalone HTML report path.")] = None,
    timeout: Annotated[float, typer.Option(min=0.1)] = 10.0,
    max_actions: Annotated[int, typer.Option(min=1)] = 100,
    seed: Annotated[int | None, typer.Option()] = None,
    stress_count: Annotated[int, typer.Option(min=0, help="Number of generated stress scenarios.")] = 50,
    confirm_stress_target: Annotated[bool, typer.Option(help="Confirm the stress target is disposable test data.")] = False,
    fail_on_inconclusive: Annotated[bool, typer.Option()] = False,
    allow_nonlocal: Annotated[bool, typer.Option()] = False,
    verbose: Annotated[bool, typer.Option()] = False,
) -> None:
    """Run happy, adversarial, stress, or all explicitly selected modes."""
    load_dotenv()
    if mode not in {"happy", "adversarial", "stress", "all"}:
        raise typer.BadParameter("must be happy, adversarial, stress, or all", param_hint="--mode")
    if html_report is not None and report.resolve() == html_report.resolve():
        raise typer.BadParameter("JSON and HTML report paths must be different", param_hint="--html-report")
    try:
        result = execute(
            base_url,
            mode=mode,  # type: ignore[arg-type]
            timeout=timeout,
            max_actions=max_actions,
            seed=seed,
            allow_nonlocal=allow_nonlocal,
            stress_count=stress_count,
            confirm_stress_target=confirm_stress_target,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--base-url") from exc
    writer = ReportWriter()
    target = writer.write(result, report)
    html_target = writer.render_html(result, html_report) if html_report is not None else None
    writer.terminal_summary(result, console)
    console.print(f"Report: {target.resolve()}")
    if html_target is not None:
        console.print(f"HTML report: {html_target.resolve()}")
    if verbose:
        console.print_json(result.model_dump_json())
    raise typer.Exit(exit_code(result, fail_on_inconclusive))


@app.command("render-report")
def render_report_command(
    source: Annotated[
        Path,
        typer.Argument(help="Validated JSON report to render."),
    ],
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="HTML output path."),
    ] = None,
) -> None:
    """Render a validated JSON report as a static HTML artifact."""

    writer = ReportWriter()
    try:
        report = writer.load(source)
        html_target = output or source.with_suffix(".html")
        if source.resolve() == html_target.resolve():
            raise ReportSchemaError("JSON source and HTML output paths must be different")
        target = writer.render_html(report, html_target)
    except (OSError, json.JSONDecodeError, ValidationError, ReportSchemaError) as exc:
        raise typer.BadParameter(str(exc), param_hint="source") from exc
    console.print(f"HTML report: {target.resolve()}")

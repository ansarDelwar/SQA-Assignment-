from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from rich.console import Console
from rich.table import Table

from .models import QAReport, SummaryReport


class ReportSchemaError(ValueError):
    """Raised when serialized report data violates the published JSON Schema."""


def validate_report_payload(payload: Any) -> None:
    """Validate JSON-compatible data against the Pydantic-generated schema."""

    schema = QAReport.model_json_schema()
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    errors = sorted(validator.iter_errors(payload), key=lambda item: list(item.absolute_path))
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "<root>"
        raise ReportSchemaError(f"report JSON Schema violation at {location}: {error.message}")


def summarize(report: QAReport) -> SummaryReport:
    statuses = [item.status for item in report.adversarial]
    held = statuses.count("HELD")
    breached = statuses.count("BREACHED")
    inconclusive = statuses.count("INCONCLUSIVE")
    errors = statuses.count("ERROR")
    risks = [item.rule for item in report.adversarial if item.status == "BREACHED"]
    skipped: list[str] = []
    selected = set(report.run.selected_modes)
    if not report.happy_path.executed:
        skipped.append("happy_path")
    if "adversarial" not in selected and not report.adversarial:
        skipped.append("adversarial")
    if not report.stress.executed:
        skipped.append("stress")

    if report.stress.executed and report.stress.violated:
        risks.append("stress_scenarios")

    if (report.happy_path.executed and report.happy_path.status == "FAIL") or breached or (
        report.stress.executed and report.stress.violated
    ):
        overall = "FAIL"
    elif report.discovery.status == "ERROR" or (
        report.happy_path.executed and report.happy_path.status == "ERROR"
    ) or errors or (report.stress.executed and report.stress.errored):
        overall = "ERROR"
    elif (report.happy_path.executed and report.happy_path.status == "INCONCLUSIVE") or inconclusive or (
        report.stress.executed and (report.stress.incomplete or report.stress.uncertain)
    ):
        overall = "INCONCLUSIVE"
    else:
        overall = "PASS"

    return SummaryReport(
        overall_status=overall,
        held=held,
        breached=breached,
        inconclusive=inconclusive,
        errors=errors,
        skipped=skipped,
        highest_risk_findings=risks,
    )


class ReportWriter:
    def payload(self, report: QAReport) -> dict[str, Any]:
        payload = report.model_dump(mode="json")
        validate_report_payload(payload)
        return payload

    def write(self, report: QAReport, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.payload(report)
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        QAReport.model_validate_json(serialized)
        target.write_text(serialized, encoding="utf-8")
        return target

    def load(self, path: str | Path) -> QAReport:
        source = Path(path)
        payload = json.loads(source.read_text(encoding="utf-8"))
        validate_report_payload(payload)
        return QAReport.model_validate(payload)

    def render_html(self, report: QAReport, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.payload(report)
        def h(value: Any) -> str:
            return html.escape(str(value), quote=True)

        def dump(value: Any) -> str:
            return h(json.dumps(value, indent=2, ensure_ascii=False, default=str))

        def evidence_details(steps: list[Any]) -> str:
            if not steps:
                return "<p>No HTTP evidence was recorded.</p>"
            return "".join(
                f"<details><summary>{h(step.step_name)} — {h(step.method)} {h(step.status_code or 'transport error')}</summary>"
                f"<p>{h(step.interpretation)}</p>"
                f"<h5>Assertions</h5><pre>{dump([item.model_dump(mode='json') for item in step.deterministic_assertions])}</pre>"
                f"<h5>Sanitized request</h5><pre>{dump(step.request_body)}</pre>"
                f"<h5>Sanitized response</h5><pre>{dump(step.response_body)}</pre></details>"
                for step in steps
            )

        controls = "".join(
            "<tr>"
            f"<td>{h(item.rule)}</td>"
            f"<td>{h(item.severity)}</td>"
            f"<td>{h(item.origin)}</td>"
            f"<td><span class='badge {h(item.status.lower())}'>{h(item.status)}</span></td>"
            f"<td>{h(item.explanation)}<details><summary>Assertions and evidence</summary>"
            f"<pre>{dump([assertion.model_dump(mode='json') for assertion in item.assertions])}</pre>"
            f"{evidence_details(item.steps)}</details></td>"
            "</tr>"
            for item in report.adversarial
        ) or '<tr><td colspan="5">No adversarial controls were executed.</td></tr>'
        skipped = ", ".join(report.summary.skipped) or "None"
        limitations = "".join(f"<li>{h(item)}</li>" for item in report.discovery.limitations) or "<li>None recorded.</li>"
        operations = "".join(
            f"<li><code>{h(item.method)} {h(item.path)}</code></li>" for item in report.discovery.operations
        ) or "<li>No operations indexed.</li>"
        happy_assertions = []
        for step in report.happy_path.steps:
            happy_assertions.extend(step.deterministic_assertions)
        stress_denominator = report.stress.completed + report.stress.violated
        violation_rate = (
            f"{(report.stress.violated / stress_denominator * 100):.1f}%"
            if stress_denominator
            else "not computable"
        )
        stress_outcomes = "".join(
            f"<details><summary>#{item.index} {h(item.name)} — {h(item.status)}</summary>"
            f"<p>{h(item.explanation)}</p><pre>{dump(item.inputs)}</pre>{evidence_details(item.evidence)}</details>"
            for item in report.stress.outcomes
        ) or "<p>No stress scenario outcomes were recorded.</p>"
        narrative = {
            "PASS": "No demonstrated financial failure was found in the executed, observable checks.",
            "FAIL": "At least one executed check demonstrated a business-control failure.",
            "ERROR": "A runtime or verification error prevented a clean conclusion and no higher-priority failure superseded it.",
            "INCONCLUSIVE": "Available evidence was insufficient for at least one executed check; this is not a pass.",
        }[report.summary.overall_status]
        raw_json = dump(payload)
        document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>P2P QA Report {html.escape(report.run.id)}</title>
  <style>
    :root {{ color-scheme: light; --ink:#172033; --muted:#58657a; --line:#d7deea; --panel:#f7f9fc; }}
    * {{ box-sizing: border-box; }} body {{ font-family: ui-sans-serif, system-ui, sans-serif; margin: 0; color: var(--ink); background:#eef2f7; }}
    main {{ max-width: 1180px; margin:auto; padding:2rem; }} .hero, section {{ background:white; border:1px solid var(--line); border-radius:14px; padding:1.25rem; margin-bottom:1rem; }}
    .hero {{ border-top:7px solid #334155; }} .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(135px,1fr)); gap:.75rem; }}
    .card {{ background:var(--panel); border-radius:10px; padding:.8rem; }} .card strong {{ display:block; font-size:1.35rem; }}
    table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; }} th, td {{ border-bottom: 1px solid var(--line); padding: .65rem; text-align: left; vertical-align:top; }} th {{ background: var(--panel); }}
    code, pre {{ background: var(--panel); }} pre {{ border: 1px solid var(--line); padding: .8rem; overflow: auto; white-space:pre-wrap; word-break:break-word; }}
    details {{ margin:.5rem 0; }} summary {{ cursor:pointer; font-weight:600; }} dt {{ font-weight:700; }} dd {{ margin:0 0 .55rem; color:var(--muted); overflow-wrap:anywhere; }}
    .badge {{ display:inline-block; border-radius:999px; padding:.2rem .55rem; font-weight:750; }} .pass,.held,.completed {{ background:#dcfce7;color:#166534; }} .fail,.breached,.violated {{ background:#fee2e2;color:#991b1b; }} .error {{ background:#ffedd5;color:#9a3412; }} .inconclusive,.uncertain,.incomplete {{ background:#fef3c7;color:#92400e; }}
    button {{ border:0;border-radius:8px;padding:.65rem 1rem;background:#1e293b;color:white;cursor:pointer; }}
    @media(max-width:680px) {{ main {{ padding:.7rem; }} table {{ display:block; overflow-x:auto; }} }}
    @media print {{ body {{ background:white; }} main {{ max-width:none;padding:0; }} button {{ display:none; }} section,.hero {{ break-inside:avoid;border-color:#bbb; }} details {{ display:block; }} details > * {{ display:block; }} }}
  </style>
</head>
<body>
<main>
  <div class="hero"><button type="button" onclick="window.print()">Print / Save as PDF</button>
  <h1>P2P QA Report</h1><h2><span class="badge {h(report.summary.overall_status.lower())}">{h(report.summary.overall_status)}</span></h2><p>{h(narrative)}</p></div>
  <section><h2>Run metadata</h2><dl><dt>Run</dt><dd>{h(report.run.id)}</dd><dt>Target</dt><dd>{h(report.run.target)}</dd><dt>Started</dt><dd>{h(report.run.started_at.isoformat())}</dd><dt>Finished</dt><dd>{h(report.run.finished_at.isoformat() if report.run.finished_at else 'not recorded')}</dd><dt>Schema hash</dt><dd>{h(report.run.schema_hash)}</dd><dt>Modes</dt><dd>{h(', '.join(report.run.selected_modes) or 'none')}</dd><dt>Skipped</dt><dd>{h(skipped)}</dd></dl></section>
  <section><h2>Summary</h2><div class="cards"><div class="card"><span>Held</span><strong>{report.summary.held}</strong></div><div class="card"><span>Breached</span><strong>{report.summary.breached}</strong></div><div class="card"><span>Inconclusive</span><strong>{report.summary.inconclusive}</strong></div><div class="card"><span>Errors</span><strong>{report.summary.errors}</strong></div></div></section>
  <section><h2>Discovery</h2><p>Status: <strong>{h(report.discovery.status)}</strong></p><h3>Limitations</h3><ul>{limitations}</ul><details><summary>Indexed operations</summary><ul>{operations}</ul></details></section>
  <section><h2>Happy path</h2><p>Status: <strong>{h(report.happy_path.status if report.happy_path.executed else 'SKIPPED')}</strong></p><pre>{dump([item.model_dump(mode='json') for item in happy_assertions])}</pre>{evidence_details(report.happy_path.steps)}</section>
  <section><h2>Financial controls</h2>
  <table>
    <thead><tr><th>Rule</th><th>Severity</th><th>Origin</th><th>Verdict</th><th>Explanation / evidence</th></tr></thead>
    <tbody>{controls}</tbody>
  </table>
  </section>
  <section><h2>Stress</h2><div class="cards"><div class="card"><span>Requested</span><strong>{report.stress.requested}</strong></div><div class="card"><span>Started</span><strong>{report.stress.started}</strong></div><div class="card"><span>Completed</span><strong>{report.stress.completed}</strong></div><div class="card"><span>Incomplete</span><strong>{report.stress.incomplete}</strong></div><div class="card"><span>Uncertain</span><strong>{report.stress.uncertain}</strong></div><div class="card"><span>Errored</span><strong>{report.stress.errored}</strong></div><div class="card"><span>Violated</span><strong>{report.stress.violated}</strong></div></div><p>Observed violation rate: <strong>{h(violation_rate)}</strong>. Denominator: {stress_denominator} conclusively completed or violated scenarios. Incomplete, uncertain, and errored scenarios are excluded, so a zero rate is not proof of complete coverage.</p>{stress_outcomes}</section>
  <section><details><summary>Validated JSON evidence</summary><pre>{raw_json}</pre></details></section>
</main>
</body>
</html>
"""
        target.write_text(document, encoding="utf-8")
        return target

    def terminal_summary(self, report: QAReport, console: Console | None = None) -> None:
        console = console or Console()
        table = Table(title=f"P2P QA {report.run.id}")
        table.add_column("Area")
        table.add_column("Result")
        table.add_row("Discovery", report.discovery.status)
        table.add_row(
            "Happy path",
            report.happy_path.status if report.happy_path.executed else "SKIPPED",
        )
        for result in report.adversarial:
            table.add_row(result.rule, result.status)
        table.add_row(
            "Stress",
            (
                f"violated={report.stress.violated}, errors={report.stress.errored}"
                if report.stress.executed
                else "SKIPPED"
            ),
        )
        table.add_row("Overall", report.summary.overall_status)
        console.print(table)


def exit_code(report: QAReport, fail_on_inconclusive: bool = False) -> int:
    if report.summary.overall_status == "FAIL":
        return 1
    if report.summary.overall_status == "ERROR":
        return 2
    if fail_on_inconclusive and report.summary.overall_status == "INCONCLUSIVE":
        return 3
    return 0

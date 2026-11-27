from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from importlib.metadata import entry_points
from pathlib import Path

import pytest
from pydantic import ValidationError

from p2p_qa.models import (
    ControlResult,
    DiscoveryReport,
    HappyPathReport,
    QAReport,
    RunInfo,
    SummaryReport,
    StressReport,
)
from p2p_qa.reporting import ReportSchemaError, ReportWriter, exit_code, summarize, validate_report_payload
from p2p_qa.cli import app
from typer.testing import CliRunner


def report(happy="PASS", overall="PASS", breached=0, inconclusive=0, discovery="PASS"):
    return QAReport(
        run=RunInfo(
            id="qa-test",
            started_at=datetime.now(timezone.utc),
            target="http://localhost:8000",
            schema_hash="abc",
            selected_modes=["happy", "adversarial"],
        ),
        discovery=DiscoveryReport(status=discovery),
        happy_path=HappyPathReport(status=happy),
        adversarial=[],
        summary=SummaryReport(overall_status=overall, breached=breached, inconclusive=inconclusive),
    )


def test_report_serialization_round_trip(tmp_path):
    result = report()
    result.happy_path.monetary_values = {"invoice_amount": Decimal("10.2300")}
    result.adversarial.append(
        ControlResult(
            rule="overpayment_protection",
            status="HELD",
            monetary_values={"received_value": Decimal("10.2300")},
        )
    )
    writer = ReportWriter()
    target = writer.write(result, tmp_path / "report.json")
    raw = json.loads(target.read_text(encoding="utf-8"))
    loaded = writer.load(target)
    assert loaded.run.id == "qa-test"
    assert raw["happy_path"]["monetary_values"]["invoice_amount"] == "10.2300"
    assert loaded.happy_path.monetary_values["invoice_amount"] == Decimal("10.2300")
    assert loaded.happy_path.monetary_values["invoice_amount"].as_tuple().exponent == -4


def test_json_schema_rejects_invalid_report_status():
    payload = report().model_dump(mode="json")
    payload["summary"]["overall_status"] = "SKIPPED"
    with pytest.raises(ReportSchemaError):
        validate_report_payload(payload)


def test_skipped_work_is_explicit_and_does_not_lower_the_verdict():
    result = report()
    result.happy_path = HappyPathReport(
        status="INCONCLUSIVE",
        executed=False,
        skip_reason="Happy-path mode was not selected.",
    )
    result.run.selected_modes = ["adversarial"]
    result.summary = summarize(result)
    assert result.summary.overall_status == "PASS"
    assert result.summary.skipped == ["happy_path", "stress"]


def test_skipped_result_models_reject_contradictory_execution_data():
    with pytest.raises(ValidationError, match="skipped happy path"):
        HappyPathReport(status="FAIL", executed=False, skip_reason="not selected")
    with pytest.raises(ValidationError, match="cannot report execution counts"):
        StressReport(executed=False, skip_reason="not selected", violated=1)


def test_cli_exit_codes():
    assert exit_code(report()) == 0
    assert exit_code(report(overall="FAIL", breached=1)) == 1
    assert exit_code(report(happy="FAIL", overall="FAIL")) == 1
    assert exit_code(report(overall="INCONCLUSIVE", inconclusive=1), True) == 3
    assert exit_code(report(overall="INCONCLUSIVE", inconclusive=1), False) == 0
    assert exit_code(report(happy="INCONCLUSIVE", overall="ERROR", discovery="ERROR")) == 2


def test_actual_cli_propagates_exit_policy(monkeypatch, tmp_path):
    cli = CliRunner()
    monkeypatch.setattr("p2p_qa.cli.execute", lambda *args, **kwargs: report(overall="FAIL", breached=1))
    result = cli.invoke(app, ["run", "--report", str(tmp_path / "breach.json")])
    assert result.exit_code == 1

    monkeypatch.setattr(
        "p2p_qa.cli.execute",
        lambda *args, **kwargs: report(happy="INCONCLUSIVE", overall="INCONCLUSIVE", inconclusive=1),
    )
    result = cli.invoke(
        app,
        ["run", "--report", str(tmp_path / "inconclusive.json"), "--fail-on-inconclusive"],
    )
    assert result.exit_code == 3


def test_cli_help_and_console_entry_point_are_available():
    cli = CliRunner()
    for arguments in (["--help"], ["discover", "--help"], ["run", "--help"], ["render-report", "--help"]):
        result = cli.invoke(app, arguments)
        assert result.exit_code == 0, result.output
    scripts = {item.name for item in entry_points(group="console_scripts")}
    assert "p2p-qa" in scripts


def test_installed_module_and_console_script_help_smoke():
    module = subprocess.run(
        [sys.executable, "-m", "p2p_qa", "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert module.returncode == 0, module.stderr
    assert "render-report" in module.stdout

    script_name = "p2p-qa.exe" if os.name == "nt" else "p2p-qa"
    console_script = Path(sys.executable).with_name(script_name)
    assert console_script.is_file(), f"console script was not installed at {console_script}"
    entry_point = subprocess.run(
        [str(console_script), "--help"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert entry_point.returncode == 0, entry_point.stderr
    assert "discover" in entry_point.stdout


def test_render_report_creates_static_html(tmp_path):
    writer = ReportWriter()
    source = writer.write(report(), tmp_path / "report.json")
    cli = CliRunner()
    target = tmp_path / "report.html"
    result = cli.invoke(app, ["render-report", str(source), "--output", str(target)])
    assert result.exit_code == 0, result.output
    rendered = target.read_text(encoding="utf-8")
    assert "<!doctype html>" in rendered
    assert "Validated JSON evidence" in rendered


def test_html_escapes_hostile_content_and_includes_print_controls(tmp_path):
    result = report()
    result.discovery.limitations = ['<script>alert("x")</script>']
    result.adversarial = [
        ControlResult(rule='<img src=x onerror=alert(1)>', status="INCONCLUSIVE", explanation="</details><script>x</script>")
    ]
    target = ReportWriter().render_html(result, tmp_path / "safe.html")
    rendered = target.read_text(encoding="utf-8")
    assert '<script>alert("x")</script>' not in rendered
    assert "&lt;script&gt;" in rendered
    assert "Print / Save as PDF" in rendered
    assert "external assets" not in rendered.lower()


def test_offline_render_refuses_json_html_path_collision(tmp_path):
    source = ReportWriter().write(report(), tmp_path / "report.json")
    result = CliRunner().invoke(app, ["render-report", str(source), "--output", str(source)])
    assert result.exit_code != 0
    assert source.read_text(encoding="utf-8").lstrip().startswith("{")


def test_run_generates_json_and_html_without_changing_exit_code(monkeypatch, tmp_path):
    monkeypatch.setattr("p2p_qa.cli.execute", lambda *args, **kwargs: report(overall="FAIL", breached=1))
    json_path = tmp_path / "run.json"
    html_path = tmp_path / "run.html"
    result = CliRunner().invoke(
        app,
        ["run", "--report", str(json_path), "--html-report", str(html_path)],
    )
    assert result.exit_code == 1
    assert json_path.is_file()
    assert html_path.is_file()

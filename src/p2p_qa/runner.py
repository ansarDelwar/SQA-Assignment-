from __future__ import annotations

import random
import secrets
from datetime import datetime, timezone
from typing import Literal

import httpx

from .agents import AdversarialAgent, ExplorationAgent
from .client import ActionLimitExceeded, ApiClient
from .deep import DeepProbeAgent
from .llm import make_reasoner
from .models import HappyPathReport, ModelConfiguration, QAReport, RunInfo, StressReport, SummaryReport
from .reporting import summarize
from .schema import SchemaExplorer
from .stress import StressAgent


def make_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"qa-{stamp}-{secrets.token_hex(3)}"


def execute(
    base_url: str,
    *,
    mode: Literal["happy", "adversarial", "stress", "all"] = "all",
    timeout: float = 10.0,
    max_actions: int = 100,
    seed: int | None = None,
    allow_nonlocal: bool = False,
    stress_count: int = 50,
    confirm_stress_target: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> QAReport:
    if isinstance(stress_count, bool) or not isinstance(stress_count, int) or stress_count < 0:
        raise ValueError("stress_count must be a non-negative integer")
    if seed is not None:
        random.seed(seed)
    run_id = make_run_id()
    started = datetime.now(timezone.utc)
    reasoner = make_reasoner()
    with ApiClient(
        base_url,
        timeout=timeout,
        max_actions=max_actions,
        allow_nonlocal=allow_nonlocal,
        transport=transport,
    ) as client:
        explorer = SchemaExplorer(client)
        discovery = explorer.discover()
        if mode in {"happy", "all"}:
            try:
                happy = ExplorationAgent(client, explorer, reasoner, run_id).run()
            except ActionLimitExceeded as exc:
                happy = HappyPathReport(status="ERROR", resources={"limitation": str(exc)})
        else:
            happy = HappyPathReport(
                status="INCONCLUSIVE",
                executed=False,
                skip_reason="Happy-path mode was not selected.",
            )
        if mode in {"adversarial", "all"}:
            adversarial = AdversarialAgent(client, explorer, reasoner, run_id).run()
            if not any(item.rule == "execution_action_budget" for item in adversarial):
                adversarial.extend(DeepProbeAgent(client, explorer, reasoner, run_id).run())
        else:
            adversarial = []
        if mode in {"stress", "all"} and confirm_stress_target:
            stress = StressAgent(
                client,
                explorer,
                reasoner,
                run_id,
                count=stress_count,
                seed=seed,
            ).run()
        elif mode in {"stress", "all"}:
            stress = StressReport(
                skip_reason="Stress mode requires explicit disposable-target confirmation."
            )
        else:
            stress = StressReport()
    selected_modes = []
    if mode in {"happy", "all"}:
        selected_modes.append("happy")
    if mode in {"adversarial", "all"}:
        selected_modes.append("adversarial")
    if mode in {"stress", "all"} and stress.executed:
        selected_modes.append("stress")
    report = QAReport(
        run=RunInfo(
            id=run_id,
            started_at=started,
            finished_at=datetime.now(timezone.utc),
            target=base_url,
            schema_hash=explorer.schema_hash,
            model_configuration=ModelConfiguration(
                provider=("deterministic" if reasoner.model_name == "deterministic-fallback" else "openai"),
                model=reasoner.model_name,
                enabled=reasoner.model_name != "deterministic-fallback",
            ),
            seed=seed,
            selected_modes=selected_modes,
        ),
        discovery=discovery,
        happy_path=happy,
        adversarial=adversarial,
        stress=stress,
        summary=SummaryReport(overall_status="INCONCLUSIVE"),
    )
    report.summary = summarize(report)
    return report

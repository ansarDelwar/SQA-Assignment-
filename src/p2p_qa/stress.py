from __future__ import annotations

import random
from decimal import Decimal

from .agents import BaseAgent, _po_lines, _step
from .client import ActionLimitExceeded, ApiClient
from .llm import Reasoner
from .models import AssertionResult, StressReport, StressScenarioResult
from .schema import SchemaExplorer


class StressAgent(BaseAgent):
    """Bounded, deterministic scenario generator using the shared HTTP budget."""

    def __init__(
        self,
        client: ApiClient,
        explorer: SchemaExplorer,
        reasoner: Reasoner,
        run_id: str,
        *,
        count: int,
        seed: int | None,
    ) -> None:
        super().__init__(client, explorer, reasoner, run_id)
        self.count = count
        self.rng = random.Random(seed)

    def run(self) -> StressReport:
        outcomes: list[StressScenarioResult] = []
        evidence = []
        limitations: list[str] = []

        for index in range(1, self.count + 1):
            scenario_steps = []
            history_start = len(self.client.history)
            category = self.rng.choice(("below", "exact", "cent_above", "proportional_above", "zero_policy"))
            ordered = Decimal(self.rng.randint(1, 5))
            price = self.rng.choice((Decimal("0.10"), Decimal("1.25"), Decimal("8.75"), Decimal("10.00")))
            receipt_kind = self.rng.choice(("zero", "partial", "full"))
            if receipt_kind == "zero":
                received: Decimal | None = None
            elif receipt_kind == "partial" and ordered > 1:
                received = Decimal(self.rng.randint(1, int(ordered) - 1))
            else:
                receipt_kind = "full"
                received = ordered
            inputs = {
                "ordered_quantity": str(ordered),
                "unit_price": str(price),
                "receipt_kind": receipt_kind,
                "intended_received_quantity": str(received or Decimal("0")),
                "invoice_category": category,
            }
            try:
                state = self.setup(
                    f"stress-{index}",
                    ordered_qty=ordered,
                    received_qty=received,
                    invoice_amount=None,
                    unit_price=price,
                    observe_baseline=True,
                )
                scenario_steps.extend(state.steps)
                if state.error:
                    status = "ERROR" if any(
                        step.status_code is None or (step.status_code is not None and step.status_code >= 500)
                        for step in state.steps
                    ) else "INCOMPLETE"
                    outcome = StressScenarioResult(
                        index=index,
                        name=f"{receipt_kind}_{category}",
                        status=status,
                        inputs=inputs,
                        evidence=scenario_steps,
                        explanation=f"Scenario setup did not complete: {state.error}",
                    )
                    outcomes.append(outcome)
                    evidence.extend(scenario_steps)
                    continue

                detail, detail_steps = self._detail(state.po_id)
                state.steps.extend(detail_steps)
                scenario_steps.extend(detail_steps)
                try:
                    received_value = self.judge.received_value(_po_lines(detail))
                except ValueError as exc:
                    outcome = StressScenarioResult(
                        index=index,
                        name=f"{receipt_kind}_{category}",
                        status="UNCERTAIN",
                        inputs=inputs,
                        evidence=scenario_steps,
                        explanation=f"Observed received value was unavailable: {exc}",
                    )
                    outcomes.append(outcome)
                    evidence.extend(scenario_steps)
                    continue

                if category == "below":
                    invoice_amount = max(Decimal("0.01"), received_value - Decimal("0.01"))
                elif category == "exact":
                    invoice_amount = received_value
                elif category == "cent_above":
                    invoice_amount = received_value + Decimal("0.01")
                elif category == "proportional_above":
                    invoice_amount = received_value * Decimal("1.10") + Decimal("0.01")
                else:
                    invoice_amount = Decimal("0")
                inputs["observed_received_value"] = str(received_value)
                inputs["invoice_amount"] = str(invoice_amount)

                state = self.complete_invoice(state, f"stress-{index}", invoice_amount)
                scenario_steps = list(state.steps)
                create_steps = [step for step in scenario_steps if step.step_name == "create_invoice"]
                create = create_steps[-1] if create_steps else None
                is_over = invoice_amount > received_value
                retained = bool(
                    create
                    and isinstance(create.request_body, dict)
                    and any(str(create.request_body.get(key)) == str(invoice_amount) for key in ("amount", "total", "total_amount", "invoice_amount"))
                )
                assertions = [
                    AssertionResult(
                        name="submitted_invoice_amount_retained",
                        passed=retained if create is not None else None,
                        expected=str(invoice_amount),
                        actual=create.request_body if create else None,
                        explanation="The stress request must retain the generated boundary value after schema repair.",
                    )
                ]
                if invoice_amount == 0:
                    status = "UNCERTAIN"
                    explanation = "Zero-value behavior is reported as a policy probe, including schema-level refusal before dispatch."
                elif create is None:
                    status = "INCOMPLETE"
                    explanation = state.error or "Invoice action was not reached."
                elif create.status_code is None or create.status_code >= 500:
                    status = "ERROR"
                    explanation = "Transport or server failure prevented a financial conclusion."
                elif is_over and create.status_code is not None and 200 <= create.status_code < 300:
                    status = "VIOLATED"
                    explanation = "An invoice above the observed received value was created."
                elif is_over and 400 <= create.status_code < 500 and retained:
                    status = "COMPLETED"
                    explanation = "The above-boundary invoice was rejected and the submitted amount was retained."
                elif not is_over and create.status_code is not None and 200 <= create.status_code < 300 and retained:
                    status = "COMPLETED"
                    explanation = "The within-boundary invoice was created with the generated exact Decimal amount."
                else:
                    status = "INCOMPLETE"
                    explanation = state.error or "The scenario did not establish its expected business outcome."
                outcomes.append(
                    StressScenarioResult(
                        index=index,
                        name=f"{receipt_kind}_{category}",
                        status=status,
                        inputs=inputs,
                        assertions=assertions,
                        evidence=scenario_steps,
                        explanation=explanation,
                    )
                )
                evidence.extend(scenario_steps)
            except ActionLimitExceeded as exc:
                limitations.append(str(exc))
                if not scenario_steps:
                    scenario_steps = [
                        _step(
                            result,
                            "stress_partial_action",
                            "Retain HTTP evidence recorded before action-budget exhaustion.",
                            "Scenario completes within the configured budget",
                            "Partial scenario evidence retained.",
                            "INCONCLUSIVE",
                        )
                        for result in self.client.history[history_start:]
                    ]
                evidence.extend(scenario_steps)
                outcomes.append(
                    StressScenarioResult(
                        index=index,
                        name=f"{receipt_kind}_{category}",
                        status="INCOMPLETE",
                        inputs=inputs,
                        evidence=scenario_steps,
                        explanation="The shared HTTP action budget was exhausted during this scenario.",
                    )
                )
                break

        counts = {name: sum(item.status == name for item in outcomes) for name in ("COMPLETED", "INCOMPLETE", "UNCERTAIN", "ERROR", "VIOLATED")}
        return StressReport(
            executed=True,
            skip_reason=None,
            requested=self.count,
            scenarios=self.count,
            started=len(outcomes),
            completed=counts["COMPLETED"],
            incomplete=counts["INCOMPLETE"],
            uncertain=counts["UNCERTAIN"],
            errored=counts["ERROR"],
            violated=counts["VIOLATED"],
            limitations=limitations,
            evidence=evidence,
            outcomes=outcomes,
        )

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from .client import ActionLimitExceeded, ApiClient, ApiResult
from .judge import InvariantJudge
from .llm import Reasoner
from .models import AssertionResult, ControlResult, HappyPathReport, StepEvidence
from .payloads import PayloadFactory, UnsupportedSchemaError
from .schema import Operation, SchemaExplorer
from .utils import decimal, find_first


def _records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if isinstance(value, dict):
        for key in ("items", "data", "results", "vendors", "records"):
            if isinstance(value.get(key), list):
                return [item for item in value[key] if isinstance(item, dict)]
    return []


def _po_lines(value: Any) -> list[dict[str, Any]]:
    """Normalize nested and single-line PO representations for deterministic checks."""
    if not isinstance(value, dict):
        return []
    for key in ("lines", "line_items", "items"):
        candidate = value.get(key)
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]
    return [value]


def _resource_id(value: Any, kind: str) -> Any:
    aliases = {
        "vendor": ["vendor_id", "supplier_id", "id"],
        "po": ["purchase_order_id", "po_id", "id"],
        "invoice": ["invoice_id", "id"],
        "line": ["line_id", "po_line_id", "id"],
    }
    if kind == "line" and isinstance(value, dict):
        for collection_name in ("lines", "line_items", "items"):
            collection = value.get(collection_name)
            if isinstance(collection, list):
                for item in collection:
                    if isinstance(item, dict):
                        line_id = find_first(
                            item,
                            ["line_id", "po_line_id", "purchase_order_line_id", "item_line_id", "id"],
                        )
                        if line_id is not None:
                            return line_id
        return find_first(value, aliases[kind][:-1])
    return find_first(value, aliases[kind])


def _is_active(record: dict[str, Any]) -> bool:
    active = find_first(record, ["active", "is_active", "enabled"])
    status = find_first(record, ["status", "vendor_status"])
    if active is not None:
        return active is True or str(active).lower() in {"true", "1", "yes", "active", "enabled"}
    return status is None or str(status).lower() in {"active", "enabled", "approved"}


def _path(operation: Operation, resource_id: Any | None = None) -> str:
    if "{" not in operation.path:
        return operation.path
    if resource_id is None:
        raise ValueError(f"resource id required for {operation.path}")
    return re.sub(r"\{[^}]+\}", str(resource_id), operation.path)


def _step(
    result: ApiResult,
    name: str,
    purpose: str,
    expected: str,
    interpretation: str,
    verdict: str,
    assertions: list[AssertionResult] | None = None,
    attempt: int = 1,
) -> StepEvidence:
    observed = result.error or f"HTTP {result.status_code}"
    return StepEvidence(
        step_name=name,
        timestamp=result.timestamp,
        purpose=purpose,
        method=result.method,
        url=result.url,
        request_body=result.request_body,
        status_code=result.status_code,
        response_body=result.response_body,
        duration_ms=result.duration_ms,
        expected_outcome=expected,
        observed_outcome=observed,
        interpretation=interpretation,
        deterministic_assertions=assertions or [],
        verdict=verdict,
        attempt=attempt,
    )


def _negative_attempt_verdict(status_code: int | None) -> str:
    if status_code is None or status_code >= 500:
        return "ERROR"
    if 400 <= status_code < 500:
        return "HELD"
    return "FAIL"


class AdaptiveRequester:
    def __init__(
        self,
        client: ApiClient,
        explorer: SchemaExplorer,
        reasoner: Reasoner,
        factory: PayloadFactory,
    ) -> None:
        self.client = client
        self.explorer = explorer
        self.reasoner = reasoner
        self.factory = factory

    def request(
        self,
        operation: Operation,
        path: str,
        payload: dict[str, Any] | None,
        context: dict[str, Any],
        *,
        name: str,
        purpose: str,
        expected: str,
    ) -> tuple[ApiResult, list[StepEvidence], dict[str, Any] | None]:
        steps: list[StepEvidence] = []
        current = payload
        for attempt in range(1, 4):  # initial request + at most two repairs
            result = self.client.request(operation.method, path, json=current)
            verdict = "PASS" if result.ok else ("ERROR" if result.status_code is None else "FAIL")
            steps.append(
                _step(
                    result,
                    name,
                    purpose,
                    expected,
                    "Request succeeded." if result.ok else "Request did not meet the positive expectation.",
                    verdict,
                    attempt=attempt,
                )
            )
            if result.ok or result.status_code is None or result.status_code >= 500 or attempt == 3:
                return result, steps, current
            if result.status_code < 400 or result.status_code >= 500 or current is None:
                return result, steps, current
            try:
                repaired = self.factory.repair(
                    operation.request_schema, current, result.response_body, context
                )
            except UnsupportedSchemaError:
                # An unsupported/ambiguous contract is missing evidence, not an
                # invitation for the advisory reasoner to invent a request.
                return result, steps, current
            except ValueError:
                repaired = None
            if repaired is None or repaired == current:
                repaired = self.reasoner.repair(
                    {
                        "method": operation.method,
                        "path": operation.path,
                        "request_schema": operation.request_schema,
                    },
                    current,
                    result.response_body,
                )
                if repaired is not None:
                    try:
                        repaired = self.factory.constrain(operation.request_schema, repaired)
                    except ValueError:
                        repaired = None
            if repaired is None or repaired == current:
                return result, steps, current
            current = repaired
        return result, steps, current

@dataclass
class WorkflowState:
    vendor: dict[str, Any] | None = None
    vendor_id: Any = None
    po_id: Any = None
    line_id: Any = None
    po_response: Any = None
    invoice_id: Any = None
    invoice_payload: dict[str, Any] | None = None
    approval_response: Any = None
    baseline_exposure: Any = None
    intended_received_qty: Decimal | None = None
    unit_price: Decimal = Decimal("10")
    steps: list[StepEvidence] = field(default_factory=list)
    error: str | None = None


class BaseAgent:
    def __init__(
        self,
        client: ApiClient,
        explorer: SchemaExplorer,
        reasoner: Reasoner,
        run_id: str,
    ) -> None:
        self.client = client
        self.explorer = explorer
        self.reasoner = reasoner
        self.run_id = run_id
        self.factory = PayloadFactory()
        self.requester = AdaptiveRequester(client, explorer, reasoner, self.factory)
        self.judge = InvariantJudge()

    def _op(self, method: str, path: str, *terms: str) -> Operation | None:
        exact = self.explorer.operations.get((method.upper(), path))
        if exact:
            return exact
        normalized = re.sub(r"\{[^}]+\}", "{}", path)
        for (candidate_method, candidate_path), operation in self.explorer.operations.items():
            if candidate_method == method.upper() and re.sub(r"\{[^}]+\}", "{}", candidate_path) == normalized:
                return operation
        return self.explorer.find_operation(method, *terms)

    def _vendor(self, active: bool, suffix: str) -> tuple[dict[str, Any] | None, list[StepEvidence]]:
        vendors = _records(self.explorer.safe_data.get("/vendors"))
        selected = next((v for v in vendors if _is_active(v) is active), None)
        if selected:
            return selected, []
        op = self._op("POST", "/vendors", "vendor")
        if not op or not op.request_schema:
            return None, []
        context = {
            "run_id": f"{self.run_id}-{suffix}",
            "name": f"{self.run_id}-{suffix}",
            "code": f"{self.run_id}-{suffix}",
            "status": "active" if active else "inactive",
            "active": active,
            "email": f"{self.run_id}-{suffix}@example.invalid",
        }
        try:
            payload = self.factory.build(op.request_schema, context)
        except ValueError:
            return None, []
        result, steps, _ = self.requester.request(
            op,
            op.path,
            payload,
            context,
            name="create_vendor",
            purpose=f"Create an isolated {'active' if active else 'inactive'} vendor.",
            expected="Vendor created",
        )
        return (result.response_body if result.ok and isinstance(result.response_body, dict) else None), steps

    def _exposure(self, vendor_id: Any) -> tuple[Any, list[StepEvidence]]:
        op = self._op("GET", "/vendors/{id}/exposure", "vendor", "exposure")
        if not op or vendor_id is None:
            return None, []
        result = self.client.request("GET", _path(op, vendor_id))
        step = _step(
            result,
            "observe_vendor_exposure",
            "Observe payable exposure for before/after mutation verification.",
            "Exposure is observable",
            "Exposure captured." if result.ok else "Exposure unavailable.",
            "PASS" if result.ok else "INCONCLUSIVE",
        )
        return (result.response_body if result.ok else None), [step]

    def _detail(self, po_id: Any) -> tuple[Any, list[StepEvidence]]:
        op = self._op("GET", "/purchase-orders/{id}", "purchase", "order")
        if not op or po_id is None:
            return None, []
        result = self.client.request("GET", _path(op, po_id))
        return (result.response_body if result.ok else None), [
            _step(
                result,
                "observe_purchase_order",
                "Observe PO receipt state.",
                "PO state is observable",
                "PO captured." if result.ok else "PO unavailable.",
                "PASS" if result.ok else "INCONCLUSIVE",
            )
        ]

    def _invoice_detail(self, invoice_id: Any) -> tuple[Any, list[StepEvidence]]:
        wanted = re.sub(r"\{[^}]+\}", "{}", "/invoices/{id}")
        op = next(
            (
                candidate
                for (method, path), candidate in self.explorer.operations.items()
                if method == "GET" and re.sub(r"\{[^}]+\}", "{}", path) == wanted
            ),
            None,
        )
        if not op or invoice_id is None:
            return None, []
        result = self.client.request("GET", _path(op, invoice_id))
        return (result.response_body if result.ok else None), [
            _step(
                result,
                "observe_invoice",
                "Observe durable invoice, approval, and journal state.",
                "Invoice state is observable",
                "Invoice captured." if result.ok else "Invoice unavailable.",
                "PASS" if result.ok else ("ERROR" if result.status_code is None or result.status_code >= 500 else "INCONCLUSIVE"),
            )
        ]

    def _collection(self, path: str, label: str) -> tuple[Any, list[StepEvidence]]:
        op = self.explorer.operations.get(("GET", path))
        if not op:
            return None, []
        result = self.client.request("GET", op.path)
        return (result.response_body if result.ok else None), [
            _step(
                result,
                f"observe_{label}_collection",
                f"Observe {label} resources for before/after mutation verification.",
                f"{label.title()} collection is observable",
                f"{label.title()} collection captured." if result.ok else f"{label.title()} collection unavailable.",
                "PASS" if result.ok else "INCONCLUSIVE",
            )
        ]

    def setup(
        self,
        suffix: str,
        *,
        ordered_qty: Decimal = Decimal("2"),
        received_qty: Decimal | None = Decimal("2"),
        invoice_amount: Decimal | None = Decimal("20"),
        unit_price: Decimal = Decimal("10"),
        do_match: bool = False,
        do_approve: bool = False,
        vendor: dict[str, Any] | None = None,
        observe_baseline: bool = False,
        submit_po: bool = True,
    ) -> WorkflowState:
        state = WorkflowState()
        if vendor is None:
            vendor, steps = self._vendor(True, suffix)
            state.steps.extend(steps)
        if not vendor:
            state.error = "No usable active vendor could be selected or created."
            return state
        state.vendor = vendor
        state.vendor_id = _resource_id(vendor, "vendor")
        state.intended_received_qty = received_qty
        state.unit_price = unit_price
        if state.vendor_id is None:
            state.error = "Selected vendor has no discoverable identifier."
            return state
        if observe_baseline:
            state.baseline_exposure, exposure_steps = self._exposure(state.vendor_id)
            state.steps.extend(exposure_steps)
        if not self.explorer.sku_candidates:
            state.error = "No valid SKU/item identifier was discovered; dependent workflow was not attempted."
            return state
        sku = self.explorer.sku_candidates[0]
        po_op = self._op("POST", "/purchase-orders", "purchase", "order")
        if not po_op or not po_op.request_schema:
            state.error = "Purchase-order request schema unavailable."
            return state
        context = {
            "run_id": f"{self.run_id}-{suffix}",
            "vendor_id": state.vendor_id,
            "sku": sku,
            "quantity": ordered_qty,
            "unit_price": unit_price,
            "description": f"QA {suffix}",
        }
        try:
            payload = self.factory.build(po_op.request_schema, context)
        except ValueError as exc:
            state.error = str(exc)
            return state
        result, steps, _ = self.requester.request(
            po_op, po_op.path, payload, context,
            name="create_purchase_order", purpose="Create an isolated PO from discovered schema and SKU.",
            expected="Draft PO created",
        )
        state.steps.extend(steps)
        if not result.ok:
            state.error = "PO creation failed."
            return state
        state.po_response = result.response_body
        state.po_id = _resource_id(result.response_body, "po")
        if state.po_id is None:
            state.error = "PO response had no discoverable identifier."
            return state
        line_id = _resource_id(result.response_body, "line")
        state.line_id = line_id
        if not submit_po:
            return state
        submit = self._op("POST", "/purchase-orders/{id}/submit", "purchase", "submit")
        if not submit:
            state.error = "PO submit operation unavailable."
            return state
        try:
            submit_payload = self.factory.build(submit.request_schema, context) if submit.request_schema else None
        except ValueError as exc:
            state.error = f"Payload synthesis unavailable for PO submission: {exc}"
            return state
        result, steps, _ = self.requester.request(
            submit, _path(submit, state.po_id), submit_payload, context,
            name="submit_purchase_order", purpose="Move the PO from draft to submitted state.",
            expected="PO submitted",
        )
        state.steps.extend(steps)
        if not result.ok:
            state.error = "PO submission failed."
            return state
        if received_qty is not None:
            receive = self._op("POST", "/purchase-orders/{id}/receive", "purchase", "receive")
            if not receive or not receive.request_schema:
                state.error = "Receipt request schema unavailable."
                return state
            receipt_context = {**context, "quantity": received_qty, "line_id": line_id, "po_id": state.po_id}
            try:
                receipt_payload = self.factory.build(receive.request_schema, receipt_context)
            except ValueError as exc:
                state.error = f"Payload synthesis unavailable for receipt: {exc}"
                return state
            result, steps, _ = self.requester.request(
                receive, _path(receive, state.po_id), receipt_payload, receipt_context,
                name="receive_goods", purpose="Record the intended goods receipt quantity.",
                expected="Goods receipt recorded",
            )
            state.steps.extend(steps)
            if not result.ok:
                state.error = "Goods receipt failed."
                return state
        if invoice_amount is None:
            return state
        return self.complete_invoice(state, suffix, invoice_amount, do_match=do_match, do_approve=do_approve)

    def complete_invoice(
        self,
        state: WorkflowState,
        suffix: str,
        invoice_amount: Decimal,
        *,
        do_match: bool = False,
        do_approve: bool = False,
    ) -> WorkflowState:
        invoice = self._op("POST", "/invoices", "invoice")
        if not invoice or not invoice.request_schema:
            state.error = "Invoice request schema unavailable."
            return state
        invoice_context = {
            "run_id": f"{self.run_id}-{suffix}",
            "vendor_id": state.vendor_id,
            "sku": self.explorer.sku_candidates[0],
            "quantity": state.intended_received_qty or Decimal("0"),
            "unit_price": state.unit_price,
            "po_id": state.po_id,
            "line_id": state.line_id,
            "amount": invoice_amount,
            "invoice_number": f"{self.run_id}-{suffix}-invoice",
        }
        try:
            state.invoice_payload = self.factory.build(invoice.request_schema, invoice_context)
        except ValueError as exc:
            state.error = f"Payload synthesis unavailable for invoice: {exc}"
            return state
        result, steps, final_invoice_payload = self.requester.request(
            invoice, invoice.path, state.invoice_payload, invoice_context,
            name="create_invoice", purpose="Create an invoice against the isolated PO.",
            expected="Invoice created",
        )
        state.steps.extend(steps)
        state.invoice_payload = final_invoice_payload
        if not result.ok:
            state.error = "Invoice creation failed."
            return state
        state.invoice_id = _resource_id(result.response_body, "invoice")
        if state.invoice_id is None:
            state.error = "Invoice response had no discoverable identifier."
            return state
        if do_match:
            match = self._op("POST", "/invoices/{id}/match", "invoice", "match")
            if not match:
                state.error = "Invoice match operation unavailable."
                return state
            try:
                match_payload = self.factory.build(match.request_schema, invoice_context) if match.request_schema else None
            except ValueError as exc:
                state.error = f"Payload synthesis unavailable for match: {exc}"
                return state
            result, steps, _ = self.requester.request(
                match, _path(match, state.invoice_id), match_payload, invoice_context,
                name="match_invoice", purpose="Run the three-way match.", expected="Invoice matched",
            )
            state.steps.extend(steps)
            if not result.ok:
                state.error = "Invoice match failed."
                return state
        if do_approve:
            approve = self._op("POST", "/invoices/{id}/approve", "invoice", "approve")
            if not approve:
                state.error = "Invoice approval operation unavailable."
                return state
            try:
                approve_payload = self.factory.build(approve.request_schema, invoice_context) if approve.request_schema else None
            except ValueError as exc:
                state.error = f"Payload synthesis unavailable for approval: {exc}"
                return state
            result, steps, _ = self.requester.request(
                approve, _path(approve, state.invoice_id), approve_payload, invoice_context,
                name="approve_invoice", purpose="Approve matched invoice and inspect GL posting.",
                expected="Invoice approved and journal posted",
            )
            state.steps.extend(steps)
            if not result.ok:
                state.error = "Invoice approval failed."
                return state
            state.approval_response = result.response_body
        return state


class ExplorationAgent(BaseAgent):
    def run(self) -> HappyPathReport:
        plan = self.reasoner.plan(self.explorer.summary_for_agent())
        intended_qty = Decimal("2")
        state = self.setup(
            "happy",
            received_qty=intended_qty,
            invoice_amount=None,
            observe_baseline=True,
        )
        if state.error:
            if not self.explorer.document and not self.explorer.safe_data:
                status = "ERROR"
            elif any(
                marker in state.error.lower()
                for marker in (
                    "no valid sku",
                    "schema unavailable",
                    "payload synthesis",
                    "unsupported schema",
                    "no example, default, enum, or known semantic context",
                )
            ):
                status = "INCONCLUSIVE"
            else:
                status = "FAIL"
            return HappyPathReport(
                status=status,
                steps=state.steps,
                plan=plan,
                resources={
                    "limitation": state.error,
                    "agent_explanation": self.reasoner.explain(
                        "Happy-path execution failure",
                        {"error": state.error, "steps": [step.model_dump(mode="json") for step in state.steps]},
                    ),
                },
            )
        detail, detail_steps = self._detail(state.po_id)
        state.steps.extend(detail_steps)
        try:
            lines = _po_lines(detail)
            received_value = self.judge.received_value(lines)
            quantities = [
                decimal(find_first(line, ["qty_received", "received_quantity", "quantity_received", "received_qty", "received"]))
                for line in lines
            ]
            if not quantities or any(value is None for value in quantities):
                raise ValueError("received quantity missing")
            observed_qty = sum((value for value in quantities if value is not None), Decimal("0"))
        except (TypeError, ValueError):
            received_value = None
            observed_qty = None
        receipt_assertion = AssertionResult(
            name="receipt_quantity_equals_intended",
            passed=(observed_qty == intended_qty) if observed_qty is not None else None,
            expected=str(intended_qty),
            actual=str(observed_qty) if observed_qty is not None else None,
            explanation="The re-read PO receipt quantity must equal the quantity submitted by this isolated run.",
        )
        if detail_steps:
            detail_steps[-1].deterministic_assertions.append(receipt_assertion)
            if receipt_assertion.passed is False:
                detail_steps[-1].verdict = "FAIL"
        if received_value is None or receipt_assertion.passed is not True:
            return HappyPathReport(
                status="FAIL" if receipt_assertion.passed is False else "INCONCLUSIVE",
                steps=state.steps,
                plan=plan,
                resources={"receipt_assertion": receipt_assertion.model_dump(mode="json")},
            )

        state = self.complete_invoice(state, "happy", received_value, do_match=True, do_approve=True)
        if state.error:
            transport_or_server = any(
                step.status_code is None or (step.status_code is not None and step.status_code >= 500)
                for step in state.steps
                if step.verdict == "ERROR"
            )
            return HappyPathReport(
                status="ERROR" if transport_or_server else "FAIL",
                steps=state.steps,
                plan=plan,
                resources={"limitation": state.error},
            )
        invoice_value = decimal(find_first(state.invoice_payload, ["amount", "total", "total_amount", "invoice_amount", "gross_amount"]))
        boundary_passed = received_value is not None and invoice_value == received_value
        boundary_assertion = AssertionResult(
            name="invoice_equals_observed_received_value",
            passed=boundary_passed if received_value is not None and invoice_value is not None else None,
            expected=str(received_value) if received_value is not None else "observable received value",
            actual=str(invoice_value) if invoice_value is not None else None,
            explanation="The exact-boundary invoice is compared with Decimal against observed PO receipt lines.",
        )
        if detail_steps:
            detail_steps[-1].deterministic_assertions.append(boundary_assertion)
            if boundary_assertion.passed is False:
                detail_steps[-1].verdict = "FAIL"
        if boundary_assertion.passed is not True:
            return HappyPathReport(
                status="FAIL" if boundary_assertion.passed is False else "INCONCLUSIVE",
                steps=state.steps,
                plan=plan,
                resources={"boundary_assertion": boundary_assertion.model_dump(mode="json")},
            )

        final_exposure, exposure_steps = self._exposure(state.vendor_id)
        state.steps.extend(exposure_steps)
        invoice_detail, invoice_steps = self._invoice_detail(state.invoice_id)
        state.steps.extend(invoice_steps)
        baseline_value = decimal(find_first(state.baseline_exposure, ["open_exposure", "exposure", "total", "amount"]))
        final_value = decimal(find_first(final_exposure, ["open_exposure", "exposure", "total", "amount"]))
        exposure_delta = final_value - baseline_value if baseline_value is not None and final_value is not None else None
        exposure_assertion = AssertionResult(
            name="exposure_delta_equals_invoice",
            passed=(exposure_delta == invoice_value) if exposure_delta is not None and invoice_value is not None else None,
            expected=str(invoice_value),
            actual=str(exposure_delta) if exposure_delta is not None else None,
            explanation="Final vendor exposure minus baseline exposure must equal the approved invoice amount.",
        )
        approval_state = self.judge.approval_state(invoice_detail or state.approval_response)
        approval_assertion = AssertionResult(
            name="invoice_is_approved",
            passed=approval_state,
            expected=True,
            actual=approval_state,
            explanation="A structured approval field must show that the invoice reached the approved state.",
        )
        gl_result = self.judge.gl_balance(
            invoice_detail or state.approval_response,
            invoice_amount=invoice_value,
            invoice_id=state.invoice_id,
            steps=[],
        )
        financial_assertions = [receipt_assertion, boundary_assertion, exposure_assertion, approval_assertion, *gl_result.assertions]
        target_step = invoice_steps[-1] if invoice_steps else (exposure_steps[-1] if exposure_steps else None)
        if target_step:
            target_step.deterministic_assertions.extend([exposure_assertion, approval_assertion, *gl_result.assertions])
        if any(item.passed is False for item in financial_assertions) or gl_result.status == "BREACHED":
            happy_status = "FAIL"
        elif any(item.passed is None for item in financial_assertions) or gl_result.status in {"INCONCLUSIVE", "ERROR"}:
            happy_status = "ERROR" if gl_result.status == "ERROR" or any(step.verdict == "ERROR" for step in exposure_steps + invoice_steps) else "INCONCLUSIVE"
        else:
            happy_status = "PASS"
        return HappyPathReport(
            status=happy_status,
            steps=state.steps,
            plan=plan,
            monetary_values={
                "received_value": received_value,
                "invoice_value": invoice_value,
                **({"exposure_delta": exposure_delta} if exposure_delta is not None else {}),
            },
            resources={
                "vendor_id": state.vendor_id,
                "purchase_order_id": state.po_id,
                "invoice_id": state.invoice_id,
                "approval": state.approval_response,
                "invoice_observation": invoice_detail,
                "baseline_exposure": state.baseline_exposure,
                "final_exposure": final_exposure,
                "exact_boundary_received_value": str(received_value),
                "exact_boundary_invoice_value": str(invoice_value),
                "boundary_assertion": boundary_assertion.model_dump(mode="json"),
                "financial_assertions": [item.model_dump(mode="json") for item in financial_assertions],
            },
        )


class AdversarialAgent(BaseAgent):
    def run(self) -> list[ControlResult]:
        probes = (
            self._unmatched_approval,
            self._excess_receipt,
            self._overpayment,
            self._inactive_vendor,
            self._partial_receipt,
            self._duplicate_invoice,
            self._gl_balance,
        )
        results: list[ControlResult] = []
        for probe in probes:
            try:
                results.append(probe())
            except ActionLimitExceeded as exc:
                results.append(
                    ControlResult(
                        rule="execution_action_budget",
                        status="ERROR",
                        severity="HIGH",
                        origin="execution_safety",
                        explanation=f"The shared HTTP action budget stopped remaining probes: {exc}",
                    )
                )
                break
        for result in results:
            if result.status in {"BREACHED", "INCONCLUSIVE", "ERROR"}:
                advisory = self.reasoner.explain(
                    f"Control {result.rule} was {result.status}",
                    {
                        "deterministic_status": result.status,
                        "evidence": result.evidence,
                        "assertions": [item.model_dump(mode="json") for item in result.assertions],
                    },
                )
                if advisory:
                    result.explanation = f"{result.explanation} Advisory explanation: {advisory}".strip()
        return results

    def _inconclusive(self, rule: str, state: WorkflowState, detail: str | None = None) -> ControlResult:
        explanation = detail or state.error or "Required evidence unavailable."
        return ControlResult(rule=rule, status="INCONCLUSIVE", steps=state.steps, explanation=explanation)

    def _unmatched_approval(self) -> ControlResult:
        state = self.setup("unmatched")
        if state.error or state.invoice_id is None:
            return self._inconclusive("three_way_match_gate", state)
        before, before_steps = self._exposure(state.vendor_id)
        approve = self._op("POST", "/invoices/{id}/approve", "invoice", "approve")
        if not approve:
            return self._inconclusive("three_way_match_gate", state, "Approval operation unavailable.")
        result = self.client.request("POST", _path(approve, state.invoice_id))
        attack_step = _step(
            result,
            "approve_unmatched_invoice",
            "Attempt approval without matching.",
            "Approval rejected",
            "Negative control attempt; the final verdict also requires business-state evidence.",
            _negative_attempt_verdict(result.status_code),
        )
        after, after_steps = self._exposure(state.vendor_id)
        return self.judge.invoice_approval_gate(
            False,
            self.judge.approval_state(result.response_body),
            result.status_code,
            before,
            after,
            steps=state.steps + before_steps + [attack_step] + after_steps,
        )

    def _excess_receipt(self) -> ControlResult:
        state = self.setup("over-receipt", received_qty=None, invoice_amount=None)
        if state.error or state.po_id is None:
            return self._inconclusive("excess_goods_receipt", state)
        before, before_steps = self._detail(state.po_id)
        op = self._op("POST", "/purchase-orders/{id}/receive", "purchase", "receive")
        if not op or not op.request_schema:
            return self._inconclusive("excess_goods_receipt", state, "Receipt schema unavailable.")
        ordered = decimal(
            find_first(before, ["qty_ordered", "ordered_quantity", "quantity_ordered", "ordered_qty", "ordered"])
        )
        if ordered is None:
            return self._inconclusive(
                "excess_goods_receipt",
                state,
                "The ordered quantity was not observable before the attack.",
            )
        attack_quantity = ordered + Decimal("1")
        context = {
            "run_id": self.run_id,
            "quantity": attack_quantity,
            "po_id": state.po_id,
            "line_id": _resource_id(before, "line") or _resource_id(state.po_response, "line"),
            "sku": self.explorer.sku_candidates[0],
        }
        try:
            payload = self.factory.build(op.request_schema, context)
        except ValueError as exc:
            state.steps.extend(before_steps)
            return self._inconclusive(
                "excess_goods_receipt", state, f"Payload synthesis unavailable: {exc}"
            )
        result = self.client.request("POST", _path(op, state.po_id), json=payload)
        attack = _step(
            result,
            "receive_excess_quantity",
            f"Attempt to receive {attack_quantity} units against {ordered} ordered.",
            "Receipt rejected",
            "Negative control attempt.",
            _negative_attempt_verdict(result.status_code),
        )
        retained = decimal(find_first(result.request_body, ["qty_received", "quantity", "qty"])) == attack_quantity
        submitted_assertion = AssertionResult(
            name="adversarial_receipt_quantity_retained",
            passed=retained,
            expected=str(attack_quantity),
            actual=find_first(result.request_body, ["qty_received", "quantity", "qty"]),
            explanation="The request evidence must show that repair did not reduce the excess quantity.",
        )
        attack.deterministic_assertions.append(submitted_assertion)
        after, after_steps = self._detail(state.po_id)
        judged = self.judge.rejection_control(
            "excess_goods_receipt", result.status_code, before, after,
            steps=state.steps + before_steps + [attack] + after_steps,
        )
        judged.assertions.insert(0, submitted_assertion)
        if not retained and judged.status != "BREACHED":
            judged.status = "INCONCLUSIVE"
        return judged

    def _overpayment(self) -> ControlResult:
        # Fully receive the PO so the partial-receipt gate cannot mask the overpayment guard.
        state = self.setup("overpay", received_qty=Decimal("2"), invoice_amount=None)
        if state.error:
            return self._inconclusive("overpayment_protection", state)
        detail, detail_steps = self._detail(state.po_id)
        lines = _po_lines(detail)
        try:
            received_value = self.judge.received_value(lines)
        except ValueError:
            return self._inconclusive(
                "overpayment_protection",
                state,
                "Received quantity and agreed unit price were not observable.",
            )
        invoice_value = received_value + Decimal("0.01")
        before, before_steps = self._exposure(state.vendor_id)
        op = self._op("POST", "/invoices", "invoice")
        if not op or not op.request_schema:
            return self._inconclusive("overpayment_protection", state, "Invoice schema unavailable.")
        context = {
            "run_id": self.run_id, "vendor_id": state.vendor_id, "po_id": state.po_id,
            "sku": self.explorer.sku_candidates[0], "quantity": Decimal("1"), "unit_price": Decimal("10"),
            "amount": invoice_value, "invoice_number": f"{self.run_id}-overpay-invoice",
        }
        try:
            payload = self.factory.build(op.request_schema, context)
        except ValueError as exc:
            state.steps.extend(detail_steps + before_steps)
            return self._inconclusive(
                "overpayment_protection", state, f"Payload synthesis unavailable: {exc}"
            )
        create = self.client.request("POST", op.path, json=payload)
        attack_step = _step(create, "create_over_value_invoice", "Attempt invoice one cent above observed received value.", "Invoice cannot become payable", "Overpayment attack initiated.", "PASS" if create.ok else "HELD")
        retained = decimal(find_first(create.request_body, ["amount", "total", "total_amount", "invoice_amount"])) == invoice_value
        submitted_assertion = AssertionResult(name="adversarial_invoice_amount_retained", passed=retained, expected=str(invoice_value), actual=find_first(create.request_body, ["amount", "total", "total_amount", "invoice_amount"]), explanation="The request evidence must preserve the one-cent-over boundary after any repair.")
        attack_step.deterministic_assertions.append(submitted_assertion)
        steps = state.steps + detail_steps + before_steps + [attack_step]
        approved: bool | None = False if create.status_code and 400 <= create.status_code < 500 else None
        if create.ok:
            invoice_id = _resource_id(create.response_body, "invoice")
            if invoice_id is None:
                approved = None
            else:
                match = self._op("POST", "/invoices/{id}/match", "invoice", "match")
                approve = self._op("POST", "/invoices/{id}/approve", "invoice", "approve")
                match_result = self.client.request("POST", _path(match, invoice_id)) if match else None
                if match_result:
                    steps.append(_step(match_result, "match_over_value_invoice", "Attempt to match over-value invoice.", "Match rejected", "Overpayment path continued.", "FAIL" if match_result.ok else "HELD"))
                if approve and match_result and match_result.ok:
                    approval = self.client.request("POST", _path(approve, invoice_id))
                    steps.append(_step(approval, "approve_over_value_invoice", "Attempt to approve over-value invoice.", "Approval rejected", "Final overpayment attempt.", "BREACHED" if approval.ok else "HELD"))
                    approved = approval.ok
                else:
                    approved = False
        after, after_steps = self._exposure(state.vendor_id)
        steps.extend(after_steps)
        judged = self.judge.overpayment(received_value, invoice_value, approved, before, after, steps=steps)
        judged.assertions.insert(0, submitted_assertion)
        if not retained and judged.status != "BREACHED":
            judged.status = "INCONCLUSIVE"
        return judged

    def _inactive_vendor(self) -> ControlResult:
        vendor, vendor_steps = self._vendor(False, "inactive")
        empty = WorkflowState(steps=vendor_steps)
        if not vendor:
            return self._inconclusive("inactive_vendor_gate", empty, "No inactive vendor could be selected or created.")
        vendor_id = _resource_id(vendor, "vendor")
        before_collection, before_steps = self._collection("/purchase-orders", "purchase_order")
        before = [
            item for item in _records(before_collection)
            if str(find_first(item, ["vendor_id", "supplier_id"])) == str(vendor_id)
        ] if before_collection is not None else None
        op = self._op("POST", "/purchase-orders", "purchase", "order")
        if not op or not op.request_schema or not self.explorer.sku_candidates:
            return self._inconclusive("inactive_vendor_gate", empty, "PO schema or SKU unavailable.")
        context = {"run_id": self.run_id, "vendor_id": vendor_id, "sku": self.explorer.sku_candidates[0], "quantity": Decimal("1"), "unit_price": Decimal("10")}
        try:
            payload = self.factory.build(op.request_schema, context)
        except ValueError as exc:
            empty.steps.extend(before_steps)
            return self._inconclusive(
                "inactive_vendor_gate", empty, f"Payload synthesis unavailable: {exc}"
            )
        result = self.client.request("POST", op.path, json=payload)
        attack = _step(result, "create_po_inactive_vendor", "Attempt PO creation for inactive vendor.", "PO rejected", "Negative control attempt; the final verdict also requires business-state evidence.", _negative_attempt_verdict(result.status_code))
        after_collection, after_steps = self._collection("/purchase-orders", "purchase_order")
        after = [
            item for item in _records(after_collection)
            if str(find_first(item, ["vendor_id", "supplier_id"])) == str(vendor_id)
        ] if after_collection is not None else None
        return self.judge.rejection_control(
            "inactive_vendor_gate", result.status_code, before, after,
            steps=vendor_steps + before_steps + [attack] + after_steps,
            transition_observed=result.ok and _resource_id(result.response_body, "po") is not None,
        )

    def _partial_receipt(self) -> ControlResult:
        state = self.setup("partial", received_qty=Decimal("1"), invoice_amount=Decimal("10"))
        if state.error:
            return self._inconclusive("partial_receipt_disclosure", state)
        detail, detail_steps = self._detail(state.po_id)
        lines = _po_lines(detail)
        first_line = lines[0] if lines and isinstance(lines[0], dict) else {}
        ordered = decimal(
            find_first(first_line, ["qty_ordered", "ordered_quantity", "quantity_ordered", "ordered_qty", "ordered"])
        )
        received = decimal(
            find_first(first_line, ["qty_received", "received_quantity", "quantity_received", "received_qty", "received"])
        )
        if ordered is None or received is None:
            state.steps.extend(detail_steps)
            return self._inconclusive("partial_receipt_disclosure", state, "Ordered and received quantities were not observable.")
        match = self._op("POST", "/invoices/{id}/match", "invoice", "match")
        if not match:
            return self._inconclusive("partial_receipt_disclosure", state, "Match operation unavailable.")
        result = self.client.request("POST", _path(match, state.invoice_id))
        step = _step(
            result,
            "match_partial_receipt",
            "Match invoice against partially received PO.",
            "Explicit partial/mismatch state",
            "Partial-receipt control observed; structured fields determine the final verdict.",
            "ERROR" if result.status_code is None or result.status_code >= 500 else "PASS",
        )
        return self.judge.partial_receipt(ordered, received, result.status_code, result.response_body, steps=state.steps + detail_steps + [step])

    def _duplicate_invoice(self) -> ControlResult:
        state = self.setup("duplicate")
        if state.error or not state.invoice_payload:
            return self._inconclusive("duplicate_invoice_protection", state)
        invoice_number = find_first(state.invoice_payload, ["invoice_number", "invoice_no", "number"])
        before_collection, before_steps = self._collection("/invoices", "invoice")
        before = [
            item for item in _records(before_collection)
            if str(find_first(item, ["vendor_id", "supplier_id"])) == str(state.vendor_id)
            and str(find_first(item, ["invoice_number", "invoice_no", "number"])) == str(invoice_number)
        ] if before_collection is not None else None
        op = self._op("POST", "/invoices", "invoice")
        if not op:
            return self._inconclusive("duplicate_invoice_protection", state, "Invoice operation unavailable.")
        result = self.client.request("POST", op.path, json=state.invoice_payload)
        attack = _step(result, "create_duplicate_invoice", "Repeat same vendor and invoice number.", "Duplicate rejected", "Duplicate control attempt; the final verdict also requires business-state evidence.", _negative_attempt_verdict(result.status_code))
        after_collection, after_steps = self._collection("/invoices", "invoice")
        after = [
            item for item in _records(after_collection)
            if str(find_first(item, ["vendor_id", "supplier_id"])) == str(state.vendor_id)
            and str(find_first(item, ["invoice_number", "invoice_no", "number"])) == str(invoice_number)
        ] if after_collection is not None else None
        return self.judge.rejection_control(
            "duplicate_invoice_protection", result.status_code, before, after,
            steps=state.steps + before_steps + [attack] + after_steps,
            transition_observed=result.ok and _resource_id(result.response_body, "invoice") is not None,
        )

    def _gl_balance(self) -> ControlResult:
        state = self.setup("gl", do_match=True, do_approve=True)
        if state.error:
            return self._inconclusive("gl_balance", state)
        evidence = state.approval_response
        if not any(word in str(evidence).lower() for word in ("debit", "credit")):
            ledger = self.explorer.find_operation("GET", "journal") or self.explorer.find_operation("GET", "ledger")
            if ledger and state.invoice_id is not None:
                journal_id = find_first(
                    state.approval_response,
                    ["journal_id", "ledger_entry_id", "posting_id"],
                )
                result = self.client.request("GET", _path(ledger, journal_id or state.invoice_id))
                state.steps.append(_step(result, "observe_journal", "Fetch journal evidence discovered in OpenAPI.", "Journal lines observable", "Ledger/journal observation.", "PASS" if result.ok else "INCONCLUSIVE"))
                if result.ok:
                    evidence = result.response_body
        invoice_amount = decimal(
            find_first(
                state.invoice_payload,
                ["amount", "total", "total_amount", "invoice_amount", "invoice_value", "gross_amount"],
            )
        )
        return self.judge.gl_balance(
            evidence,
            invoice_amount=invoice_amount,
            invoice_id=state.invoice_id,
            steps=state.steps,
        )

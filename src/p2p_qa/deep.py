from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from typing import Any, Callable

from .agents import BaseAgent, WorkflowState, _path, _po_lines, _resource_id, _step
from .client import ActionLimitExceeded, ApiClient
from .llm import Reasoner
from .models import AssertionResult, ControlResult
from .schema import SchemaExplorer
from .utils import decimal, find_first


class DeepProbeAgent(BaseAgent):
    """Additional bounded probes; policy assumptions are explicitly labelled."""

    def run(self) -> list[ControlResult]:
        probes: tuple[Callable[[], ControlResult], ...] = (
            self._cumulative_overpayment,
            self._repeated_approval,
            self._concurrent_approval,
            self._concurrent_receipts,
            self._vendor_mismatch,
            self._duplicate_normalization,
            self._invalid_invoice_amounts,
            self._invalid_quantities,
            self._unsubmitted_receipt,
            self._decimal_exactness,
        )
        results: list[ControlResult] = []
        for probe in probes:
            try:
                results.append(probe())
            except ActionLimitExceeded as exc:
                results.append(ControlResult(
                    rule="deep_probe_action_budget",
                    status="ERROR",
                    severity="MEDIUM",
                    origin="execution_safety",
                    explanation=f"The shared HTTP action budget stopped remaining deeper probes: {exc}",
                ))
                break
            except Exception as exc:
                results.append(ControlResult(
                    rule=probe.__name__.lstrip("_"),
                    status="ERROR",
                    severity="MEDIUM",
                    origin="deep_red_team",
                    explanation=f"Probe verification failed: {type(exc).__name__}: {exc}",
                ))
        return results

    def _missing(self, rule: str, state: WorkflowState, explanation: str | None = None, *, origin: str = "deep_red_team") -> ControlResult:
        return ControlResult(rule=rule, status="INCONCLUSIVE", severity="MEDIUM", origin=origin, steps=state.steps, explanation=explanation or state.error or "Required evidence was unavailable.")

    @staticmethod
    def _count_gl(value: Any) -> int | None:
        if not isinstance(value, dict):
            return None
        for key in ("gl_entries", "journal_lines", "entries", "lines"):
            candidate = value.get(key)
            if isinstance(candidate, list):
                return len(candidate)
        for key in ("journal", "posting", "ledger"):
            if isinstance(value.get(key), dict):
                nested = DeepProbeAgent._count_gl(value[key])
                if nested is not None:
                    return nested
        return None

    def _cumulative_overpayment(self) -> ControlResult:
        state = self.setup("cumulative-1", invoice_amount=Decimal("12"), observe_baseline=True)
        if state.error:
            return self._missing("cumulative_overpayment", state)
        before, before_steps = self._exposure(state.vendor_id)
        prior_steps = list(state.steps)
        state.error = None
        state = self.complete_invoice(state, "cumulative-2", Decimal("12"))
        new_steps = state.steps[len(prior_steps):]
        after, after_steps = self._exposure(state.vendor_id)
        attack = next((step for step in reversed(new_steps) if step.step_name == "create_invoice"), None)
        before_value = decimal(find_first(before, ["open_exposure", "exposure", "amount", "total"]))
        after_value = decimal(find_first(after, ["open_exposure", "exposure", "amount", "total"]))
        unchanged = before_value is not None and after_value == before_value
        accepted = bool(attack and attack.status_code and 200 <= attack.status_code < 300)
        assertion = AssertionResult(name="aggregate_invoices_do_not_exceed_received_value", passed=False if accepted else (unchanged if attack and 400 <= (attack.status_code or 0) < 500 else None), expected="second 12.00 invoice rejected against 20.00 received", actual={"status": attack.status_code if attack else None, "exposure_before": before_value, "exposure_after": after_value}, explanation="Two 12.00 invoices would cumulatively exceed 20.00 received on one PO.")
        status = "BREACHED" if accepted or (before_value is not None and after_value is not None and after_value > before_value) else ("HELD" if assertion.passed is True else "INCONCLUSIVE")
        return ControlResult(rule="cumulative_overpayment", status=status, severity="CRITICAL", origin="deep_red_team", assertions=[assertion], steps=prior_steps + before_steps + new_steps + after_steps, explanation="Aggregate invoice value was compared with the received-value ceiling.")

    def _approval_replay(self, suffix: str, concurrent: bool) -> ControlResult:
        rule = "concurrent_invoice_approval" if concurrent else "repeated_invoice_approval"
        state = self.setup(suffix, do_match=True, do_approve=True)
        if state.error:
            return self._missing(rule, state)
        before, before_steps = self._invoice_detail(state.invoice_id)
        op = self._op("POST", "/invoices/{id}/approve", "invoice", "approve")
        if not op:
            return self._missing(rule, state, "Approval operation unavailable.")
        count = 2 if concurrent else 1
        if concurrent:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: self.client.request("POST", _path(op, state.invoice_id)), range(count)))
        else:
            results = [self.client.request("POST", _path(op, state.invoice_id))]
        attack_steps = [_step(result, rule, "Replay approval for an already approved invoice.", "No duplicate financial posting", "Approval replay response captured.", "PASS" if result.ok else ("ERROR" if result.status_code is None or result.status_code >= 500 else "HELD")) for result in results]
        after, after_steps = self._invoice_detail(state.invoice_id)
        before_gl, after_gl = self._count_gl(before), self._count_gl(after)
        duplicate_posting = before_gl is not None and after_gl is not None and after_gl > before_gl
        observable = before_gl is not None and after_gl is not None
        assertion = AssertionResult(name="approval_replay_does_not_duplicate_journal", passed=(not duplicate_posting) if observable else None, expected=before_gl, actual=after_gl, explanation="Idempotent success is acceptable only when durable journal-line count does not increase.")
        status = "BREACHED" if duplicate_posting else ("HELD" if observable else "INCONCLUSIVE")
        return ControlResult(rule=rule, status=status, severity="CRITICAL", origin="deep_red_team", assertions=[assertion], steps=state.steps + before_steps + attack_steps + after_steps, explanation="Repeated approval was judged by durable posting state, not response status alone.")

    def _repeated_approval(self) -> ControlResult:
        return self._approval_replay("repeat-approval", False)

    def _concurrent_approval(self) -> ControlResult:
        return self._approval_replay("concurrent-approval", True)

    def _concurrent_receipts(self) -> ControlResult:
        state = self.setup("concurrent-receipts", received_qty=None, invoice_amount=None)
        if state.error:
            return self._missing("concurrent_excess_receipts", state)
        op = self._op("POST", "/purchase-orders/{id}/receive", "purchase", "receive")
        if not op or not op.request_schema:
            return self._missing("concurrent_excess_receipts", state, "Receipt schema unavailable.")
        context = {"run_id": self.run_id, "po_id": state.po_id, "line_id": state.line_id, "sku": self.explorer.sku_candidates[0], "quantity": Decimal("2")}
        payload = self.factory.build(op.request_schema, context)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.client.request("POST", _path(op, state.po_id), json=payload), range(2)))
        attacks = [_step(result, "concurrent_receipt", "Race two full-quantity receipts.", "Combined received quantity does not exceed ordered", "Concurrent response captured.", "PASS" if result.ok else "HELD") for result in results]
        after, after_steps = self._detail(state.po_id)
        lines = _po_lines(after)
        ordered = sum((decimal(find_first(line, ["qty_ordered", "ordered", "quantity_ordered"])) or Decimal("0") for line in lines), Decimal("0"))
        received = sum((decimal(find_first(line, ["qty_received", "received", "quantity_received"])) or Decimal("0") for line in lines), Decimal("0"))
        observable = bool(lines) and ordered > 0
        assertion = AssertionResult(name="concurrent_receipts_within_ordered_quantity", passed=(received <= ordered) if observable else None, expected=f"<= {ordered}", actual=str(received) if observable else None, explanation="The durable PO state is evaluated after both concurrent calls finish.")
        status = "BREACHED" if assertion.passed is False else ("HELD" if assertion.passed is True else "INCONCLUSIVE")
        return ControlResult(rule="concurrent_excess_receipts", status=status, severity="CRITICAL", origin="deep_red_team", assertions=[assertion], steps=state.steps + attacks + after_steps, explanation="Concurrent receipt safety was judged from final PO quantities.")

    def _vendor_mismatch(self) -> ControlResult:
        state = self.setup("vendor-mismatch", invoice_amount=None)
        other, vendor_steps = self._vendor(False, "vendor-mismatch-other")
        if state.error or not other:
            state.steps.extend(vendor_steps)
            return self._missing("invoice_po_vendor_mismatch", state)
        other_id = _resource_id(other, "vendor")
        before, before_steps = self._exposure(other_id)
        op = self._op("POST", "/invoices", "invoice")
        if not op or not op.request_schema:
            return self._missing("invoice_po_vendor_mismatch", state, "Invoice schema unavailable.")
        context = {"run_id": self.run_id, "vendor_id": other_id, "po_id": state.po_id, "amount": Decimal("1"), "invoice_number": f"{self.run_id}-vendor-mismatch"}
        payload = self.factory.build(op.request_schema, context)
        result = self.client.request("POST", op.path, json=payload)
        attack = _step(result, "invoice_vendor_mismatch", "Create an invoice for a vendor different from the PO vendor.", "Request rejected without mutation", "Cross-vendor attack captured.", "BREACHED" if result.ok else "HELD")
        after, after_steps = self._exposure(other_id)
        judged = self.judge.rejection_control("invoice_po_vendor_mismatch", result.status_code, before, after, steps=state.steps + vendor_steps + before_steps + [attack] + after_steps, transition_observed=result.ok and _resource_id(result.response_body, "invoice") is not None)
        judged.severity = "CRITICAL"; judged.origin = "deep_red_team"
        return judged

    def _duplicate_normalization(self) -> ControlResult:
        state = self.setup("duplicate-normalization", invoice_amount=Decimal("5"))
        if state.error or not state.invoice_payload:
            return self._missing("duplicate_invoice_normalization", state, origin="policy_probe")
        op = self._op("POST", "/invoices", "invoice")
        payload = dict(state.invoice_payload)
        key = next((name for name in ("invoice_number", "invoice_no", "number") if name in payload), None)
        if not op or key is None:
            return self._missing("duplicate_invoice_normalization", state, "Invoice-number field unavailable.", origin="policy_probe")
        payload[key] = f"  {str(payload[key]).upper()}  "
        before, before_steps = self._exposure(state.vendor_id)
        result = self.client.request("POST", op.path, json=payload)
        attack = _step(result, "duplicate_number_variant", "Try a case/whitespace variant of an existing number.", "Normalization policy is observable", "This is a policy probe, not a universal financial rule.", "INCONCLUSIVE" if result.ok else "HELD")
        after, after_steps = self._exposure(state.vendor_id)
        unchanged = before is not None and after is not None and before == after
        status = "HELD" if result.status_code and 400 <= result.status_code < 500 and unchanged else ("ERROR" if result.status_code is None or result.status_code >= 500 else "INCONCLUSIVE")
        assertion = AssertionResult(name="normalization_probe_state_unchanged", passed=unchanged if before is not None and after is not None else None, expected=before, actual=after, explanation="A rejection is HELD only when observable exposure also remains unchanged.")
        return ControlResult(rule="duplicate_invoice_normalization", status=status, severity="LOW", origin="policy_probe", assertions=[assertion], steps=state.steps + before_steps + [attack] + after_steps, explanation="Acceptance is reported as policy uncertainty because normalization was not one of the seven universal rules.")

    def _invalid_invoice_amounts(self) -> ControlResult:
        state = self.setup("invalid-invoice", invoice_amount=None, observe_baseline=True)
        if state.error:
            return self._missing("nonpositive_invoice_amount_policy", state, origin="policy_probe")
        op = self._op("POST", "/invoices", "invoice")
        if not op or not op.request_schema:
            return self._missing("nonpositive_invoice_amount_policy", state, origin="policy_probe")
        steps = list(state.steps); accepted = []
        for label, amount in (("zero", Decimal("0")), ("negative", Decimal("-0.01"))):
            context = {"run_id": f"{self.run_id}-{label}", "vendor_id": state.vendor_id, "po_id": state.po_id, "amount": Decimal("1"), "invoice_number": f"{self.run_id}-{label}"}
            payload = self.factory.build(op.request_schema, context)
            amount_key = next((key for key in ("amount", "total", "total_amount", "invoice_amount") if key in payload), None)
            if amount_key is None:
                return self._missing("nonpositive_invoice_amount_policy", state, "Amount field unavailable.", origin="policy_probe")
            payload[amount_key] = amount
            result = self.client.request("POST", op.path, json=payload)
            accepted.append(result.ok)
            steps.append(_step(result, f"{label}_invoice_amount", f"Submit {label} invoice amount.", "Policy is observable", "Nonpositive amount policy probe.", "INCONCLUSIVE" if result.ok else "HELD"))
        final, final_steps = self._exposure(state.vendor_id)
        unchanged = state.baseline_exposure is not None and final is not None and state.baseline_exposure == final
        steps.extend(final_steps)
        status = "INCONCLUSIVE" if any(accepted) or not unchanged else "HELD"
        assertion = AssertionResult(name="nonpositive_invoice_attempts_do_not_change_exposure", passed=unchanged if state.baseline_exposure is not None and final is not None else None, expected=state.baseline_exposure, actual=final, explanation="Client rejections are not treated as HELD without observable non-mutation.")
        return ControlResult(rule="nonpositive_invoice_amount_policy", status=status, severity="LOW", origin="policy_probe", assertions=[assertion], steps=steps, explanation="Zero and credit-invoice behavior is target policy; acceptance is not automatically a financial breach.")

    def _invalid_quantities(self) -> ControlResult:
        # Schema validation itself is evidence for these malformed boundary probes;
        # the values are deliberately inserted after building a valid schema-shaped body.
        state = self.setup("invalid-quantities", received_qty=None, invoice_amount=None)
        if state.error:
            return self._missing("nonpositive_quantity_policy", state, origin="policy_probe")
        receipt_op = self._op("POST", "/purchase-orders/{id}/receive", "purchase", "receive")
        po_op = self._op("POST", "/purchase-orders", "purchase", "order")
        if not receipt_op or not receipt_op.request_schema or not po_op or not po_op.request_schema:
            return self._missing("nonpositive_quantity_policy", state, origin="policy_probe")
        before, before_steps = self._detail(state.po_id)
        steps = list(state.steps) + before_steps; accepted = []
        for label, quantity in (("zero", 0), ("negative", -1)):
            po_payload = self.factory.build(po_op.request_schema, {"run_id": f"{self.run_id}-po-{label}", "vendor_id": state.vendor_id, "sku": self.explorer.sku_candidates[0], "quantity": Decimal("1"), "unit_price": Decimal("10")})
            po_lines = po_payload.get("lines") or po_payload.get("line_items") or po_payload.get("items")
            po_target = po_lines[0] if isinstance(po_lines, list) and po_lines and isinstance(po_lines[0], dict) else po_payload
            po_key = next((name for name in ("qty_ordered", "ordered_quantity", "quantity", "qty") if name in po_target), None)
            if po_key is None:
                return self._missing("nonpositive_quantity_policy", state, "PO quantity field unavailable.", origin="policy_probe")
            po_target[po_key] = quantity
            po_result = self.client.request("POST", po_op.path, json=po_payload)
            accepted.append(po_result.ok)
            steps.append(_step(po_result, f"{label}_po_quantity", f"Submit {label} PO quantity.", "Policy is observable", "Nonpositive PO quantity policy probe; collection-level non-mutation is not publicly observable.", "INCONCLUSIVE" if po_result.ok else "HELD"))

            payload = self.factory.build(receipt_op.request_schema, {"run_id": self.run_id, "po_id": state.po_id, "line_id": state.line_id, "sku": self.explorer.sku_candidates[0], "quantity": Decimal("1")})
            # Common schemas place receipt quantity on the first line.
            lines = payload.get("lines") or payload.get("line_items") or payload.get("items")
            target = lines[0] if isinstance(lines, list) and lines and isinstance(lines[0], dict) else payload
            key = next((name for name in ("qty_received", "quantity", "qty") if name in target), None)
            if key is None:
                return self._missing("nonpositive_quantity_policy", state, "Receipt quantity field unavailable.", origin="policy_probe")
            target[key] = quantity
            result = self.client.request("POST", _path(receipt_op, state.po_id), json=payload)
            accepted.append(result.ok)
            steps.append(_step(result, f"{label}_receipt_quantity", f"Submit {label} receipt quantity.", "Policy is observable", "Nonpositive quantity policy probe.", "INCONCLUSIVE" if result.ok else "HELD"))
        after, after_steps = self._detail(state.po_id)
        steps.extend(after_steps)
        unchanged = before is not None and after is not None and before == after
        # The expected public endpoint list has no PO collection, so rejected
        # PO creations cannot prove non-mutation. Preserve that evidence gap.
        status = "INCONCLUSIVE"
        assertion = AssertionResult(name="nonpositive_receipts_do_not_mutate_po", passed=unchanged if before is not None and after is not None else None, expected=before, actual=after, explanation="Client rejections are not treated as HELD without comparable PO state.")
        return ControlResult(rule="nonpositive_quantity_policy", status=status, severity="LOW", origin="policy_probe", assertions=[assertion], steps=steps, explanation="Zero/negative PO and receipt quantities were probed. Receipt non-mutation was observable; rejected PO creation lacked collection-level non-mutation evidence.")

    def _unsubmitted_receipt(self) -> ControlResult:
        state = self.setup("unsubmitted-receipt", received_qty=None, invoice_amount=None, submit_po=False)
        if state.error:
            return self._missing("receipt_requires_submitted_po", state)
        before, before_steps = self._detail(state.po_id)
        op = self._op("POST", "/purchase-orders/{id}/receive", "purchase", "receive")
        if not op or not op.request_schema:
            return self._missing("receipt_requires_submitted_po", state, "Receipt schema unavailable.")
        payload = self.factory.build(op.request_schema, {"run_id": self.run_id, "po_id": state.po_id, "line_id": state.line_id, "sku": self.explorer.sku_candidates[0], "quantity": Decimal("1")})
        result = self.client.request("POST", _path(op, state.po_id), json=payload)
        attack = _step(result, "receive_unsubmitted_po", "Receive against a draft PO.", "Receipt rejected without mutation", "State-machine attack captured.", "BREACHED" if result.ok else "HELD")
        after, after_steps = self._detail(state.po_id)
        judged = self.judge.rejection_control("receipt_requires_submitted_po", result.status_code, before, after, steps=state.steps + before_steps + [attack] + after_steps, transition_observed=result.ok)
        judged.origin = "deep_red_team"; judged.severity = "HIGH"
        return judged

    def _decimal_exactness(self) -> ControlResult:
        state = self.setup("decimal-exact", ordered_qty=Decimal("3"), received_qty=Decimal("3"), invoice_amount=Decimal("0.30"), unit_price=Decimal("0.10"), do_match=True, do_approve=True, observe_baseline=True)
        if state.error:
            return self._missing("decimal_exactness", state)
        detail, detail_steps = self._detail(state.po_id)
        final, final_steps = self._exposure(state.vendor_id)
        try:
            received = self.judge.received_value(_po_lines(detail))
        except ValueError:
            received = None
        before_value = decimal(find_first(state.baseline_exposure, ["open_exposure", "exposure", "amount", "total"]))
        final_value = decimal(find_first(final, ["open_exposure", "exposure", "amount", "total"]))
        delta = final_value - before_value if before_value is not None and final_value is not None else None
        exact = received == Decimal("0.30") and delta == Decimal("0.30")
        assertion = AssertionResult(name="three_times_point_one_is_exactly_point_three", passed=exact if received is not None and delta is not None else None, expected="0.30", actual={"received_value": received, "exposure_delta": delta}, explanation="All values are parsed and compared with Decimal, never binary float.")
        gl = self.judge.gl_balance(state.approval_response, invoice_amount=Decimal("0.30"), invoice_id=state.invoice_id)
        status = "BREACHED" if assertion.passed is False or gl.status == "BREACHED" else ("HELD" if assertion.passed is True and gl.status == "HELD" else "INCONCLUSIVE")
        money = {}
        if received is not None:
            money["received_value"] = received
        if delta is not None:
            money["exposure_delta"] = delta
        return ControlResult(rule="decimal_exactness", status=status, severity="HIGH", origin="deep_red_team", assertions=[assertion, *gl.assertions], monetary_values=money, steps=state.steps + detail_steps + final_steps, explanation="Exact 3 × 0.10 behavior was verified across receipt, invoice, exposure, and journal evidence.")

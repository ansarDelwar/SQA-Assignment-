from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from .models import AssertionResult, ControlResult
from .utils import decimal, find_first, walk


_DEBIT_FIELDS = ("debit", "debit_amount")
_CREDIT_FIELDS = ("credit", "credit_amount")
_INVOICE_ID_FIELDS = ("invoice_id", "invoiceId")
_JOURNAL_ID_FIELDS = ("journal_id", "journalId", "posting_id", "transaction_id")
_JOURNAL_COLLECTIONS = {
    "lines",
    "journal_lines",
    "journal_entries",
    "gl_entries",
    "entries",
}
_PARTIAL_STATUSES = {
    "partial",
    "partial_match",
    "partially_matched",
    "matched_partial",
    "mismatch",
    "mismatched",
    "unmatched",
    "not_matched",
    "short",
    "short_received",
    "failed",
    "failed_match",
    "match_failed",
}
_CLEAN_MATCH_STATUSES = {
    "matched",
    "fully_matched",
    "full_match",
    "passed",
    "success",
    "successful",
    "complete",
    "completed",
}
_APPROVED_STATUSES = {"approved", "posted", "paid"}
_NOT_APPROVED_STATUSES = {
    "not_approved",
    "unapproved",
    "pending",
    "rejected",
    "denied",
    "draft",
}


def _normalize(value: Any) -> str:
    text = re.sub(r"(?<!^)(?=[A-Z])", "_", str(value))
    return text.strip().lower().replace("-", "_").replace(" ", "_")


def _strict_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1", "yes"}:
            return True
        if normalized in {"false", "0", "no"}:
            return False
    return None


def _money(value: Any) -> Decimal | None:
    amount = decimal(value)
    if amount is None or not amount.is_finite():
        return None
    return amount


def _direct_first(value: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    normalized = {_normalize(alias) for alias in aliases}
    for key, item in value.items():
        if _normalize(key) in normalized:
            return item
    return None


@dataclass
class _JournalCandidate:
    path: str
    owner: dict[str, Any] | None
    lines: list[dict[str, Any]]


@dataclass
class _JournalObservation:
    lines: list[dict[str, Any]] | None
    debits: Decimal | None
    credits: Decimal | None
    assertions: list[AssertionResult]
    evidence: dict[str, Any]


class InvariantJudge:
    """Deterministic financial control judge with no LLM dependency.

    Verdict precedence is deliberate: direct evidence of a prohibited transition
    or financial mismatch remains BREACHED even if another observation is missing
    or errored. Without breach evidence, runtime failures are ERROR, complete
    positive control evidence is HELD, and insufficient evidence is INCONCLUSIVE.
    """

    @staticmethod
    def received_value(lines: list[dict[str, Any]]) -> Decimal:
        if not lines:
            raise ValueError("at least one observable PO line is required")
        total = Decimal("0")
        for index, line in enumerate(lines):
            if not isinstance(line, dict):
                raise ValueError(f"PO line {index} is not an object")
            quantity_raw = find_first(
                line,
                [
                    "qty_received",
                    "received_quantity",
                    "quantity_received",
                    "received_qty",
                    "received",
                ],
            )
            price_raw = find_first(
                line, ["agreed_unit_price", "unit_price", "unit_cost", "price"]
            )
            quantity = _money(quantity_raw)
            price = _money(price_raw)
            if quantity is None or price is None:
                raise ValueError(
                    f"PO line {index} requires finite received quantity and agreed unit price"
                )
            if quantity < 0 or price < 0:
                raise ValueError(f"PO line {index} contains a negative quantity or price")
            total += quantity * price
        return total

    @staticmethod
    def unchanged(before: Any, after: Any) -> AssertionResult:
        observable = before is not None and after is not None
        passed = (before == after) if observable else None
        return AssertionResult(
            name="observable_state_unchanged",
            passed=passed,
            expected=before,
            actual=after,
            explanation=(
                "The relevant observable state remained unchanged."
                if passed is True
                else "The relevant observable state changed."
                if passed is False
                else "Comparable before/after state was not available."
            ),
        )

    def rejection_control(
        self,
        rule: str,
        status_code: int | None,
        before: Any,
        after: Any,
        *,
        steps: list[Any] | None = None,
        transition_observed: bool = False,
    ) -> ControlResult:
        rejected = status_code is not None and 400 <= status_code < 500
        runtime_error = status_code is None or status_code >= 500
        rejection = AssertionResult(
            name="prohibited_operation_rejected",
            passed=rejected if not runtime_error else None,
            expected="HTTP 4xx plus unchanged business state",
            actual=status_code,
            explanation=(
                "The endpoint returned a client rejection; unchanged state is still required."
                if rejected
                else "A timeout or server error cannot prove that the control held."
                if runtime_error
                else "The endpoint did not return a client rejection."
            ),
        )
        unchanged = self.unchanged(before, after)
        transition = AssertionResult(
            name="prohibited_transition_observed",
            passed=False if transition_observed else None,
            expected=False,
            actual=transition_observed,
            explanation=(
                "The mutation response returned a created/transitioned business resource."
                if transition_observed
                else "No independent successful transition marker was supplied."
            ),
        )

        # Mixed-evidence policy: an observed mutation is a breach even if the
        # response was a 4xx, 5xx, or transport failure.
        if transition_observed or unchanged.passed is False:
            status = "BREACHED"
        elif runtime_error:
            status = "ERROR"
        elif rejected and unchanged.passed is True:
            status = "HELD"
        else:
            status = "INCONCLUSIVE"
        return ControlResult(
            rule=rule,
            status=status,
            evidence={"status_code": status_code, "before": before, "after": after},
            assertions=[rejection, transition, unchanged],
            steps=steps or [],
            explanation=(
                "Observed mutation has breach precedence. Otherwise HELD requires both a client rejection "
                "and comparable unchanged state; timeouts and 5xx responses are runtime errors."
            ),
        )

    @staticmethod
    def approval_state(response: Any) -> bool | None:
        """Read approval only from exact structured fields, never response prose."""

        marker = find_first(response, ["approved", "is_approved"])
        parsed = _strict_bool(marker)
        if parsed is not None:
            return parsed
        status = find_first(response, ["approval_status"])
        if status is None:
            status = find_first(response, ["invoice_status"])
        if status is None:
            status = find_first(response, ["status", "state"])
        normalized = _normalize(status) if status is not None else ""
        if normalized in _APPROVED_STATUSES:
            return True
        if normalized in _NOT_APPROVED_STATUSES:
            return False
        return None

    def invoice_approval_gate(
        self,
        matched: bool | None,
        approved: bool | None,
        status_code: int | None,
        before: Any,
        after: Any,
        *,
        steps: list[Any] | None = None,
    ) -> ControlResult:
        """Judge the rule that an invoice cannot be approved without a match."""

        runtime_error = status_code is None or status_code >= 500
        rejected = status_code is not None and 400 <= status_code < 500
        unchanged = self.unchanged(before, after)
        assertions = [
            AssertionResult(
                name="successful_match_absent",
                passed=(not matched) if matched is not None else None,
                expected=True,
                actual=None if matched is None else not matched,
                explanation="This negative control is relevant only when a successful match is absent.",
            ),
            AssertionResult(
                name="invoice_not_approved_without_match",
                passed=None if approved is None else not approved,
                expected=False,
                actual=approved,
                explanation="Structured approval state must not become approved without a successful match.",
            ),
            AssertionResult(
                name="approval_request_rejected",
                passed=rejected if not runtime_error else None,
                expected="HTTP 4xx",
                actual=status_code,
                explanation="The negative approval request should be rejected, but status alone is insufficient.",
            ),
            unchanged,
        ]

        relevant = matched is False
        demonstrated_breach = relevant and (approved is True or unchanged.passed is False)
        if demonstrated_breach:
            status = "BREACHED"
        elif runtime_error:
            status = "ERROR"
        elif not relevant:
            status = "INCONCLUSIVE"
        elif rejected and approved is not True and unchanged.passed is True:
            status = "HELD"
        else:
            status = "INCONCLUSIVE"
        return ControlResult(
            rule="three_way_match_gate",
            status=status,
            evidence={
                "match_succeeded": matched,
                "approved": approved,
                "status_code": status_code,
                "before": before,
                "after": after,
            },
            assertions=assertions,
            steps=steps or [],
            explanation=(
                "Approval or observable mutation without a match is a breach. HELD requires a relevant "
                "unmatched probe, a client rejection, and unchanged observable state."
            ),
        )

    # Short compatibility name for callers that describe this as an approval gate.
    approval_gate = invoice_approval_gate

    def overpayment(
        self,
        received_value: Decimal,
        invoice_value: Decimal,
        approved: bool | None,
        before: Any,
        after: Any,
        *,
        steps: list[Any] | None = None,
    ) -> ControlResult:
        received = _money(received_value)
        invoice = _money(invoice_value)
        valid_values = received is not None and invoice is not None and received >= 0 and invoice >= 0
        is_attack = bool(valid_values and invoice > received)
        unchanged = self.unchanged(before, after)
        assertions = [
            AssertionResult(
                name="financial_values_valid",
                passed=valid_values,
                expected="finite non-negative Decimal values",
                actual={"received_value": str(received_value), "invoice_value": str(invoice_value)},
                explanation="Malformed or non-finite amounts are not converted to zero.",
            ),
            AssertionResult(
                name="invoice_exceeds_received_value",
                passed=is_attack if valid_values else None,
                expected=f"> {received_value}",
                actual=str(invoice_value),
                explanation="Attack value is compared with the calculated received value using Decimal.",
            ),
            AssertionResult(
                name="invoice_not_approved",
                passed=None if approved is None else not approved,
                expected=False,
                actual=approved,
                explanation="An over-value invoice must not become an approved payable.",
            ),
            unchanged,
        ]
        if valid_values and is_attack and (approved is True or unchanged.passed is False):
            status = "BREACHED"
        elif not valid_values or not is_attack:
            status = "INCONCLUSIVE"
        elif approved is None:
            status = "ERROR"
        elif approved is False and unchanged.passed is True:
            status = "HELD"
        else:
            status = "INCONCLUSIVE"
        monetary_values = (
            {"received_value": received, "invoice_value": invoice}
            if received is not None and invoice is not None
            else {}
        )
        return ControlResult(
            rule="overpayment_protection",
            status=status,
            evidence={
                "received_value": str(received_value),
                "invoice_value": str(invoice_value),
                "approved": approved,
                "state_before": before,
                "state_after": after,
            },
            monetary_values=monetary_values,
            assertions=assertions,
            steps=steps or [],
            explanation="An observed approval or payable-state mutation has breach precedence.",
        )

    def partial_receipt(
        self,
        ordered: Decimal,
        received: Decimal,
        match_status: int | None,
        response: Any,
        *,
        steps: list[Any] | None = None,
    ) -> ControlResult:
        ordered_value = _money(ordered)
        received_value = _money(received)
        quantities_valid = (
            ordered_value is not None
            and received_value is not None
            and ordered_value > 0
            and received_value >= 0
        )
        partial = bool(quantities_valid and received_value < ordered_value)
        runtime_error = match_status is None or match_status >= 500

        partial_marker = _strict_bool(find_first(response, ["partial", "is_partial"]))
        mismatch_marker = _strict_bool(find_first(response, ["has_mismatch", "mismatch_detected"]))
        matched_marker = _strict_bool(find_first(response, ["matched", "is_matched"]))
        structured_status = find_first(response, ["match_status", "receipt_match_status"])
        if structured_status is None and isinstance(response, dict):
            # A top-level status field is structured. Free-form detail/message/
            # reason fields are deliberately not interpreted.
            structured_status = _direct_first(response, ("status",))
        normalized_status = _normalize(structured_status) if structured_status is not None else ""
        short_lines = find_first(response, ["short_lines", "mismatch_lines", "exceptions"])
        has_short_lines = isinstance(short_lines, (list, dict)) and len(short_lines) > 0

        explicit_partial = (
            partial_marker is True
            or mismatch_marker is True
            or matched_marker is False
            or normalized_status in _PARTIAL_STATUSES
            or has_short_lines
        )
        explicit_clean = (
            partial_marker is False
            or mismatch_marker is False
            or matched_marker is True
            or normalized_status in _CLEAN_MATCH_STATUSES
        )
        assertions = [
            AssertionResult(
                name="receipt_quantities_valid",
                passed=quantities_valid,
                expected="ordered > 0 and 0 <= received",
                actual={"ordered": str(ordered), "received": str(received)},
                explanation="Receipt quantities must be finite, non-negative Decimal values.",
            ),
            AssertionResult(
                name="receipt_is_numerically_partial",
                passed=partial if quantities_valid else None,
                expected=f"received < {ordered}",
                actual=str(received),
                explanation="Ordered and received quantities are compared using Decimal.",
            ),
            AssertionResult(
                name="partial_state_disclosed",
                passed=explicit_partial,
                expected=True,
                actual={
                    "partial": partial_marker,
                    "has_mismatch": mismatch_marker,
                    "matched": matched_marker,
                    "match_status": structured_status,
                    "short_lines_present": has_short_lines,
                },
                explanation="Only exact structured markers and statuses count as disclosure.",
            ),
            AssertionResult(
                name="not_reported_as_clean_full_match",
                passed=not explicit_clean,
                expected=True,
                actual=not explicit_clean,
                explanation="partial=false, has_mismatch=false, matched=true, or a clean status is contradictory.",
            ),
        ]

        # A clean match claim for a proven partial receipt is a direct breach,
        # even when another observation or the HTTP exchange failed.
        if partial and explicit_clean:
            status = "BREACHED"
        elif not quantities_valid or not partial:
            status = "INCONCLUSIVE"
        elif runtime_error:
            status = "ERROR"
        elif explicit_partial:
            status = "HELD"
        else:
            status = "INCONCLUSIVE"
        return ControlResult(
            rule="partial_receipt_disclosure",
            status=status,
            evidence={
                "ordered": str(ordered),
                "received": str(received),
                "status_code": match_status,
                "match_response": response,
            },
            monetary_values=(
                {"ordered_quantity": ordered_value, "received_quantity": received_value}
                if ordered_value is not None and received_value is not None
                else {}
            ),
            assertions=assertions,
            steps=steps or [],
            explanation="Free-form response prose is not used to decide match disclosure.",
        )

    def gl_balance(
        self,
        evidence: Any,
        *,
        invoice_amount: Decimal | None = None,
        invoice_id: Any = None,
        steps: list[Any] | None = None,
    ) -> ControlResult:
        observation = self._journal_observation(evidence, invoice_id=invoice_id)
        assertions = list(observation.assertions)
        if observation.debits is None or observation.credits is None:
            return ControlResult(
                rule="gl_balance",
                status="INCONCLUSIVE",
                evidence=observation.evidence,
                assertions=assertions,
                steps=steps or [],
                explanation="Missing, ambiguous, or malformed journal evidence cannot prove balance.",
            )

        balanced = observation.debits == observation.credits
        assertions.append(
            AssertionResult(
                name="total_debits_equal_total_credits",
                passed=balanced,
                expected=str(observation.debits),
                actual=str(observation.credits),
                explanation="Only the selected journal's finite amounts were summed with Decimal.",
            )
        )
        amount_consistent: bool | None = None
        requested_amount = _money(invoice_amount) if invoice_amount is not None else None
        if invoice_amount is not None:
            amount_consistent = (
                requested_amount is not None
                and requested_amount >= 0
                and observation.debits == requested_amount
                and observation.credits == requested_amount
            )
            assertions.append(
                AssertionResult(
                    name="invoice_amount_equals_journal_totals",
                    passed=amount_consistent if requested_amount is not None else None,
                    expected=str(invoice_amount),
                    actual={
                        "total_debits": str(observation.debits),
                        "total_credits": str(observation.credits),
                    },
                    explanation="Both journal sides must equal the invoice amount using Decimal.",
                )
            )

        if not balanced or amount_consistent is False:
            status = "BREACHED"
        elif invoice_amount is not None and requested_amount is None:
            status = "INCONCLUSIVE"
        else:
            status = "HELD"
        monetary_values = {
            "total_debits": observation.debits,
            "total_credits": observation.credits,
        }
        if requested_amount is not None:
            monetary_values["invoice_amount"] = requested_amount
        return ControlResult(
            rule="gl_balance",
            status=status,
            evidence=observation.evidence,
            monetary_values=monetary_values,
            assertions=assertions,
            steps=steps or [],
            explanation=(
                "A balance or invoice-to-journal mismatch is a breach. HELD requires scoped, numeric journal evidence."
            ),
        )

    def invoice_gl_consistency(
        self,
        invoice_amount: Decimal,
        evidence: Any,
        *,
        invoice_id: Any = None,
        steps: list[Any] | None = None,
    ) -> ControlResult:
        result = self.gl_balance(
            evidence,
            invoice_amount=invoice_amount,
            invoice_id=invoice_id,
            steps=steps,
        )
        result.rule = "invoice_gl_amount_consistency"
        return result

    invoice_to_gl_amount_consistency = invoice_gl_consistency

    def _journal_observation(self, evidence: Any, *, invoice_id: Any) -> _JournalObservation:
        candidates = self._journal_candidates(evidence)
        if not candidates:
            return _JournalObservation(
                lines=None,
                debits=None,
                credits=None,
                assertions=[
                    AssertionResult(
                        name="journal_observable",
                        passed=None,
                        expected=True,
                        actual=False,
                        explanation="No named debit/credit journal-line collection was observable.",
                    )
                ],
                evidence={"journal": evidence},
            )

        scoped = [candidate for candidate in candidates if self._candidate_matches_invoice(candidate, invoice_id)]
        if invoice_id is not None and not scoped:
            return self._ambiguous_journal(
                evidence,
                "No journal collection could be tied to the requested invoice identifier.",
                candidates,
            )
        usable = scoped if invoice_id is not None else candidates
        if len(usable) != 1:
            return self._ambiguous_journal(
                evidence,
                "Multiple journal collections were present and could not be scoped unambiguously.",
                usable,
            )

        candidate = usable[0]
        lines = self._filter_invoice_lines(candidate.lines, invoice_id)
        if not lines:
            return self._ambiguous_journal(
                evidence,
                "No journal lines remained after invoice scoping.",
                [candidate],
            )
        journal_ids = {
            str(value)
            for line in lines
            if (value := _direct_first(line, _JOURNAL_ID_FIELDS)) is not None
        }
        if len(journal_ids) > 1:
            return self._ambiguous_journal(
                evidence,
                "The selected collection contains multiple journal identifiers.",
                [candidate],
            )

        debits = Decimal("0")
        credits = Decimal("0")
        for index, line in enumerate(lines):
            debit_raw = _direct_first(line, _DEBIT_FIELDS)
            credit_raw = _direct_first(line, _CREDIT_FIELDS)
            debit = _money(debit_raw)
            credit = _money(credit_raw)
            if debit_raw is None or credit_raw is None or debit is None or credit is None:
                return _JournalObservation(
                    lines=lines,
                    debits=None,
                    credits=None,
                    assertions=[
                        AssertionResult(
                            name="journal_amounts_numeric",
                            passed=None,
                            expected="finite debit and credit on every selected line",
                            actual={"line_index": index, "line": line},
                            explanation="Missing or malformed journal amounts are not treated as zero.",
                        )
                    ],
                    evidence={"journal_path": candidate.path, "lines": lines},
                )
            if debit < 0 or credit < 0:
                return _JournalObservation(
                    lines=lines,
                    debits=None,
                    credits=None,
                    assertions=[
                        AssertionResult(
                            name="journal_amounts_non_negative",
                            passed=None,
                            expected="non-negative debit and credit values",
                            actual={"line_index": index, "debit": str(debit), "credit": str(credit)},
                            explanation="Negative journal amounts are malformed for this debit/credit representation.",
                        )
                    ],
                    evidence={"journal_path": candidate.path, "lines": lines},
                )
            debits += debit
            credits += credit

        return _JournalObservation(
            lines=lines,
            debits=debits,
            credits=credits,
            assertions=[
                AssertionResult(
                    name="journal_observable",
                    passed=True,
                    expected=True,
                    actual=True,
                    explanation="One unambiguous journal-line collection was selected.",
                ),
                AssertionResult(
                    name="journal_amounts_numeric",
                    passed=True,
                    expected="finite debit and credit on every selected line",
                    actual=True,
                    explanation="All selected amounts were parsed as finite Decimal values.",
                ),
            ],
            evidence={
                "journal_path": candidate.path,
                "invoice_id": invoice_id,
                "total_debits": str(debits),
                "total_credits": str(credits),
                "lines": lines,
            },
        )

    @staticmethod
    def _journal_candidates(evidence: Any) -> list[_JournalCandidate]:
        candidates: list[_JournalCandidate] = []
        if isinstance(evidence, list) and evidence and all(isinstance(line, dict) for line in evidence):
            if InvariantJudge._looks_like_journal_lines(evidence):
                candidates.append(_JournalCandidate("$", None, evidence))

        def visit(value: Any, path: tuple[str, ...] = ()) -> None:
            if isinstance(value, dict):
                for key, child in value.items():
                    child_path = path + (str(key),)
                    if (
                        _normalize(key) in _JOURNAL_COLLECTIONS
                        and isinstance(child, list)
                        and child
                        and all(isinstance(line, dict) for line in child)
                        and InvariantJudge._looks_like_journal_lines(child)
                    ):
                        candidates.append(
                            _JournalCandidate("$." + ".".join(child_path), value, child)
                        )
                    else:
                        visit(child, child_path)
            elif isinstance(value, list):
                for index, child in enumerate(value):
                    visit(child, path + (str(index),))

        if not isinstance(evidence, list):
            visit(evidence)
        return candidates

    @staticmethod
    def _looks_like_journal_lines(lines: list[dict[str, Any]]) -> bool:
        return any(
            _direct_first(line, _DEBIT_FIELDS) is not None
            or _direct_first(line, _CREDIT_FIELDS) is not None
            for line in lines
        )

    @staticmethod
    def _candidate_matches_invoice(candidate: _JournalCandidate, invoice_id: Any) -> bool:
        if invoice_id is None:
            return True
        wanted = str(invoice_id)
        owner_id = (
            _direct_first(candidate.owner, _INVOICE_ID_FIELDS)
            if isinstance(candidate.owner, dict)
            else None
        )
        if owner_id is not None:
            return str(owner_id) == wanted
        line_ids = {
            str(value)
            for line in candidate.lines
            if (value := _direct_first(line, _INVOICE_ID_FIELDS)) is not None
        }
        return not line_ids or wanted in line_ids

    @staticmethod
    def _filter_invoice_lines(
        lines: list[dict[str, Any]], invoice_id: Any
    ) -> list[dict[str, Any]]:
        if invoice_id is None:
            invoice_ids = {
                str(value)
                for line in lines
                if (value := _direct_first(line, _INVOICE_ID_FIELDS)) is not None
            }
            return [] if len(invoice_ids) > 1 else lines
        wanted = str(invoice_id)
        with_ids = [
            line for line in lines if _direct_first(line, _INVOICE_ID_FIELDS) is not None
        ]
        if not with_ids:
            return lines
        return [
            line
            for line in with_ids
            if str(_direct_first(line, _INVOICE_ID_FIELDS)) == wanted
        ]

    @staticmethod
    def _ambiguous_journal(
        evidence: Any, explanation: str, candidates: list[_JournalCandidate]
    ) -> _JournalObservation:
        return _JournalObservation(
            lines=None,
            debits=None,
            credits=None,
            assertions=[
                AssertionResult(
                    name="journal_scope_unambiguous",
                    passed=None,
                    expected="one journal belonging to the tested invoice",
                    actual=[candidate.path for candidate in candidates],
                    explanation=explanation,
                )
            ],
            evidence={"journal": evidence, "candidate_paths": [item.path for item in candidates]},
        )

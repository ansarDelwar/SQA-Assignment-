from decimal import Decimal

import pytest

from p2p_qa.judge import InvariantJudge


def test_unmatched_approval_rejection_requires_unchanged_state():
    result = InvariantJudge().rejection_control("three_way_match_gate", 409, {"x": "1"}, {"x": "1"})
    assert result.status == "HELD"


def test_over_receipt_rejection_with_mutation_is_breached():
    result = InvariantJudge().rejection_control("excess_goods_receipt", 409, {"received": "0"}, {"received": "3"})
    assert result.status == "BREACHED"


def test_status_code_without_state_evidence_is_inconclusive():
    result = InvariantJudge().rejection_control("duplicate_invoice_protection", 409, None, None)
    assert result.status == "INCONCLUSIVE"


def test_runtime_error_is_not_held_but_observed_mutation_still_breaches():
    judge = InvariantJudge()
    timeout = judge.rejection_control("gate", None, {"count": 1}, {"count": 1})
    server_error = judge.rejection_control("gate", 503, {"count": 1}, {"count": 1})
    mixed = judge.rejection_control("gate", None, {"count": 1}, {"count": 2})
    accepted_but_unchanged = judge.rejection_control("gate", 200, {"count": 1}, {"count": 1})
    assert timeout.status == "ERROR"
    assert server_error.status == "ERROR"
    assert mixed.status == "BREACHED"
    assert accepted_but_unchanged.status == "INCONCLUSIVE"


def test_invoice_approval_gate_requires_structured_non_approval_and_unchanged_state():
    judge = InvariantJudge()
    held = judge.invoice_approval_gate(False, False, 409, {"exposure": "0"}, {"exposure": "0"})
    approved = judge.invoice_approval_gate(False, True, 200, {"exposure": "0"}, {"exposure": "10"})
    mixed = judge.invoice_approval_gate(False, True, 503, {"exposure": "0"}, None)
    unknown_match = judge.invoice_approval_gate(None, True, 200, None, None)
    assert held.status == "HELD"
    assert approved.status == "BREACHED"
    assert mixed.status == "BREACHED"
    assert unknown_match.status == "INCONCLUSIVE"
    assert judge.approval_state({"approved": False, "message": "invoice approved"}) is False
    assert judge.approval_state({"message": "invoice approved"}) is None
    assert judge.approval_state({"status": "Pending", "approval_status": "Approved"}) is True


def test_overpayment_rejection_and_vulnerable_behavior():
    held = InvariantJudge().overpayment(Decimal("10"), Decimal("10.01"), False, "0", "0")
    breached = InvariantJudge().overpayment(Decimal("10"), Decimal("10.01"), True, "0", "10.01")
    assert held.status == "HELD"
    assert breached.status == "BREACHED"
    not_an_attack = InvariantJudge().overpayment(Decimal("10"), Decimal("10"), False, "0", "0")
    assert not_an_attack.status == "INCONCLUSIVE"


def test_partial_receipt_reporting():
    held = InvariantJudge().partial_receipt(Decimal("2"), Decimal("1"), 200, {"status": "partial_match"})
    breached = InvariantJudge().partial_receipt(Decimal("2"), Decimal("1"), 200, {"status": "fully_matched"})
    false_marker = InvariantJudge().partial_receipt(
        Decimal("2"), Decimal("1"), 200, {"status": "matched", "matched": True, "partial": False}
    )
    assert held.status == "HELD"
    assert breached.status == "BREACHED"
    assert false_marker.status == "BREACHED"
    contradictory = InvariantJudge().partial_receipt(
        Decimal("2"), Decimal("1"), 200, {"status": "partial_match", "partial": True, "matched": True}
    )
    generic_rejection = InvariantJudge().partial_receipt(
        Decimal("2"), Decimal("1"), 409, {"detail": "request rejected"}
    )
    assert contradictory.status == "BREACHED"
    assert generic_rejection.status == "INCONCLUSIVE"


def test_partial_receipt_uses_structured_meaning_not_misleading_prose():
    judge = InvariantJudge()
    false_partial = judge.partial_receipt(
        Decimal("2"), Decimal("1"), 200, {"partial": False, "message": "partial receipt disclosed"}
    )
    matched_false = judge.partial_receipt(
        Decimal("2"), Decimal("1"), 200, {"matched": False, "message": "fully matched"}
    )
    prose_only = judge.partial_receipt(
        Decimal("2"), Decimal("1"), 200, {"message": "partial mismatch under receipt"}
    )
    error_with_clean_claim = judge.partial_receipt(
        Decimal("2"), Decimal("1"), 503, {"match_status": "matched"}
    )
    error_with_partial_claim = judge.partial_receipt(
        Decimal("2"), Decimal("1"), 503, {"match_status": "partial_match"}
    )
    assert false_partial.status == "BREACHED"
    assert matched_false.status == "HELD"
    assert prose_only.status == "INCONCLUSIVE"
    assert error_with_clean_claim.status == "BREACHED"
    assert error_with_partial_claim.status == "ERROR"


def test_balanced_unbalanced_and_unavailable_gl():
    judge = InvariantJudge()
    balanced = judge.gl_balance({"lines": [{"debit": "10.01", "credit": "0"}, {"debit": "0", "credit": "10.01"}]})
    unbalanced = judge.gl_balance({"lines": [{"debit": "10.01", "credit": "0"}, {"debit": "0", "credit": "10.00"}]})
    missing = judge.gl_balance({"status": "approved"})
    malformed = judge.gl_balance({"lines": [{"debit": "ten", "credit": "0"}]})
    assert balanced.status == "HELD"
    assert unbalanced.status == "BREACHED"
    assert missing.status == "INCONCLUSIVE"
    assert malformed.status == "INCONCLUSIVE"


def test_journal_missing_sides_nonfinite_and_mixed_invoice_scope_are_inconclusive():
    judge = InvariantJudge()
    missing_side = judge.gl_balance({"gl_entries": [{"debit": "10.00"}, {"credit": "10.00"}]})
    nonfinite = judge.gl_balance(
        {"gl_entries": [{"debit": "NaN", "credit": "0"}, {"debit": "0", "credit": "NaN"}]}
    )
    mixed_invoices = judge.gl_balance(
        {
            "gl_entries": [
                {"invoice_id": "a", "debit": "10", "credit": "0"},
                {"invoice_id": "b", "debit": "0", "credit": "10"},
            ]
        }
    )
    multiple_collections = judge.gl_balance(
        {
            "journal": {"lines": [{"debit": "10", "credit": "0"}, {"debit": "0", "credit": "10"}]},
            "audit": {"entries": [{"debit": "99", "credit": "0"}, {"debit": "0", "credit": "99"}]},
        }
    )
    assert missing_side.status == "INCONCLUSIVE"
    assert nonfinite.status == "INCONCLUSIVE"
    assert mixed_invoices.status == "INCONCLUSIVE"
    assert multiple_collections.status == "INCONCLUSIVE"


def test_gl_is_scoped_to_invoice_and_must_equal_invoice_amount():
    evidence = {
        "journals": [
            {
                "invoice_id": "inv-1",
                "lines": [
                    {"invoice_id": "inv-1", "debit": "10.00", "credit": "0"},
                    {"invoice_id": "inv-1", "debit": "0", "credit": "10.00"},
                ],
            },
            {
                "invoice_id": "inv-2",
                "lines": [
                    {"invoice_id": "inv-2", "debit": "50.00", "credit": "0"},
                    {"invoice_id": "inv-2", "debit": "0", "credit": "50.00"},
                ],
            },
        ]
    }
    judge = InvariantJudge()
    consistent = judge.invoice_gl_consistency(Decimal("10.00"), evidence, invoice_id="inv-1")
    wrong_amount = judge.invoice_gl_consistency(Decimal("9.99"), evidence, invoice_id="inv-1")
    assert consistent.status == "HELD"
    assert consistent.rule == "invoice_gl_amount_consistency"
    assert wrong_amount.status == "BREACHED"
    assert any(
        assertion.name == "invoice_amount_equals_journal_totals" and assertion.passed is False
        for assertion in wrong_amount.assertions
    )


def test_received_value_uses_decimal():
    value = InvariantJudge().received_value([{"received_quantity": "0.1", "unit_price": "0.2"}])
    assert value == Decimal("0.02")


def test_received_value_boundaries_and_malformed_values():
    judge = InvariantJudge()
    assert judge.received_value(
        [
            {"received_quantity": "0", "unit_price": "999.99"},
            {"received_quantity": "0.0001", "unit_price": "0.0002"},
        ]
    ) == Decimal("0.00000002")
    with pytest.raises(ValueError, match="finite"):
        judge.received_value([{"received_quantity": "NaN", "unit_price": "10"}])
    with pytest.raises(ValueError, match="negative"):
        judge.received_value([{"received_quantity": "-1", "unit_price": "10"}])
    with pytest.raises(ValueError, match="finite"):
        judge.received_value([{"quantity": "1", "unit_price": "10"}])


def test_received_value_accepts_reference_fixture_field_names():
    value = InvariantJudge().received_value([{"qty_received": 2, "unit_cost": "10.00"}])
    assert value == Decimal("20.00")


def test_explanation_changes_cannot_change_deterministic_verdict():
    result = InvariantJudge().rejection_control(
        "inactive_vendor_gate", 409, {"po_count": 1}, {"po_count": 1}
    )
    original_assertions = [item.model_dump() for item in result.assertions]
    result.explanation = "An advisory model claims this was breached."
    assert result.status == "HELD"
    assert [item.model_dump() for item in result.assertions] == original_assertions


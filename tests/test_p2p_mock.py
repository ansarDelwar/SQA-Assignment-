from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import httpx
import pytest

from mock_api.p2p_mock import create_app, reset_mock_state
from p2p_qa.runner import execute


class ASGIClient:
    def __init__(self, application):
        self.application = application

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def send() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.request(method, path, **kwargs)

        return asyncio.run(send())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


class SyncASGITransport(httpx.BaseTransport):
    """Expose an ASGI mock to the synchronous evidence client without a server."""

    def __init__(self, application):
        self.client = ASGIClient(application)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode("ascii")
        response = self.client.request(
            request.method,
            path,
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            content=response.content,
            request=request,
        )


def create_po(client: ASGIClient, *, vendor_id: int = 1, ordered: int = 2) -> int:
    response = client.post(
        "/purchase-orders",
        json={
            "vendor_id": vendor_id,
            "created_by": "qa",
            "line_items": [{"sku": "STONE-1", "qty_ordered": ordered, "unit_cost": "10.00"}],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def receive_po(client: ASGIClient, po_id: int, quantity: int) -> dict:
    assert client.post(f"/purchase-orders/{po_id}/submit").status_code == 200
    response = client.post(
        f"/purchase-orders/{po_id}/receive",
        json={"received_by": "qa", "lines": [{"sku": "STONE-1", "qty_received": quantity}]},
    )
    assert response.status_code == 200, response.text
    return response.json()


def create_invoice(client: ASGIClient, po_id: int, number: str, amount: str) -> httpx.Response:
    return client.post(
        "/invoices",
        json={"vendor_id": 1, "po_id": po_id, "invoice_number": number, "amount": amount},
    )


def test_docs_vendors_openapi_and_deterministic_reset():
    application = create_app()
    client = ASGIClient(application)

    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    vendors = client.get("/vendors")
    assert vendors.status_code == 200
    assert {vendor["is_active"] for vendor in vendors.json()} == {0, 1}
    assert "/purchase-orders/{po_id}/receive" in client.get("/openapi.json").json()["paths"]

    assert create_po(client) == 1
    reset_mock_state(application)
    assert create_po(client) == 1
    reset = client.post("/_mock/reset")
    assert reset.status_code == 200
    assert reset.json()["mock_only"] is True


def test_strict_workflow_observes_receipts_balanced_gl_and_exposure():
    client = ASGIClient(create_app())
    po_id = create_po(client)
    receipt_state = receive_po(client, po_id, 2)
    assert receipt_state["receipt_status"] == "complete"
    assert receipt_state["line_items"][0]["qty_received"] == 2
    assert receipt_state["receipts"][0]["lines"][0]["qty_received"] == 2

    invoice = create_invoice(client, po_id, "INV-STRICT-1", "20.00")
    assert invoice.status_code == 201, invoice.text
    invoice_id = invoice.json()["id"]
    match = client.post(f"/invoices/{invoice_id}/match")
    assert match.status_code == 200
    assert match.json()["match_status"] == "matched"

    approval = client.post(f"/invoices/{invoice_id}/approve")
    assert approval.status_code == 200, approval.text
    payload = approval.json()
    assert payload["gl_balanced"] is True
    assert sum(Decimal(line["debit"]) for line in payload["gl_entries"]) == sum(
        Decimal(line["credit"]) for line in payload["gl_entries"]
    )
    detail = client.get(f"/invoices/{invoice_id}").json()
    assert detail["approval_status"] == "Approved"
    assert detail["gl_entries"] == payload["gl_entries"]
    exposure = client.get("/vendors/1/exposure").json()
    assert exposure["open_exposure"] == "20.00"
    assert exposure["open_invoice_count"] == 1


def test_strict_mode_enforces_financial_rules():
    client = ASGIClient(create_app())
    inactive = client.post(
        "/purchase-orders",
        json={"vendor_id": 2, "line_items": [{"sku": "STONE-1", "qty_ordered": 1}]},
    )
    assert inactive.status_code == 400

    po_id = create_po(client)
    partial = receive_po(client, po_id, 1)
    assert partial["receipt_status"] == "partial"
    over_receipt = client.post(
        f"/purchase-orders/{po_id}/receive",
        json={"lines": [{"sku": "STONE-1", "qty_received": 2}]},
    )
    assert over_receipt.status_code == 409
    overpay = create_invoice(client, po_id, "INV-OVER", "10.01")
    assert overpay.status_code == 400

    invoice = create_invoice(client, po_id, "INV-PARTIAL", "10.00")
    assert invoice.status_code == 201
    invoice_id = invoice.json()["id"]
    duplicate = create_invoice(client, po_id, "INV-PARTIAL", "10.00")
    assert duplicate.status_code == 409
    assert client.post(f"/invoices/{invoice_id}/approve").status_code == 400
    match = client.post(f"/invoices/{invoice_id}/match").json()
    assert match["match_status"] == "matched_partial"
    assert match["short_lines"]
    assert client.post(f"/invoices/{invoice_id}/approve").status_code == 400


def test_no_match_gate_changes_approval_behavior():
    client = ASGIClient(create_app("no_match_gate"))
    po_id = create_po(client)
    receive_po(client, po_id, 2)
    invoice_id = create_invoice(client, po_id, "INV-NO-GATE", "20.00").json()["id"]
    assert client.post(f"/invoices/{invoice_id}/approve").status_code == 200


def test_no_overpay_check_changes_invoice_behavior():
    client = ASGIClient(create_app("no_overpay_check"))
    po_id = create_po(client)
    receive_po(client, po_id, 2)
    invoice = create_invoice(client, po_id, "INV-OVER", "20.01")
    assert invoice.status_code == 201
    invoice_id = invoice.json()["id"]
    assert client.post(f"/invoices/{invoice_id}/match").json()["match_status"] == "matched"
    assert client.post(f"/invoices/{invoice_id}/approve").status_code == 200
    assert client.get("/vendors/1/exposure").json()["open_exposure"] == "20.01"


def test_no_inactive_gate_changes_po_behavior():
    client = ASGIClient(create_app("no_inactive_gate"))
    assert create_po(client, vendor_id=2) == 1


def test_no_duplicate_check_changes_invoice_behavior():
    client = ASGIClient(create_app("no_dup_check"))
    po_id = create_po(client)
    receive_po(client, po_id, 2)
    assert create_invoice(client, po_id, "INV-DUP", "20.00").status_code == 201
    assert create_invoice(client, po_id, "INV-DUP", "20.00").status_code == 201


def test_cumulative_invoice_ceiling_and_targeted_defect_switch():
    strict = ASGIClient(create_app())
    po_id = create_po(strict)
    receive_po(strict, po_id, 2)
    assert create_invoice(strict, po_id, "INV-CUM-1", "12.00").status_code == 201
    assert create_invoice(strict, po_id, "INV-CUM-2", "12.00").status_code == 400

    buggy = ASGIClient(create_app("cumulative_overpay"))
    buggy_po = create_po(buggy)
    receive_po(buggy, buggy_po, 2)
    assert create_invoice(buggy, buggy_po, "INV-CUM-1", "12.00").status_code == 201
    assert create_invoice(buggy, buggy_po, "INV-CUM-2", "12.00").status_code == 201


def test_over_receipt_switch_changes_receipt_behavior():
    client = ASGIClient(create_app("over_receipt"))
    po_id = create_po(client, ordered=1)
    state = receive_po(client, po_id, 2)
    assert state["line_items"][0]["qty_received"] == 2
    assert state["line_items"][0]["qty_received"] > state["line_items"][0]["qty_ordered"]


def test_partial_silent_changes_match_behavior():
    client = ASGIClient(create_app("partial_silent"))
    po_id = create_po(client)
    receive_po(client, po_id, 1)
    invoice_id = create_invoice(client, po_id, "INV-SILENT", "10.00").json()["id"]
    match = client.post(f"/invoices/{invoice_id}/match").json()
    assert match["match_status"] == "matched"
    assert "short_lines" not in match
    assert client.post(f"/invoices/{invoice_id}/approve").status_code == 200


def test_gl_unbalanced_changes_posting_behavior():
    client = ASGIClient(create_app("gl_unbalanced"))
    po_id = create_po(client)
    receive_po(client, po_id, 2)
    invoice_id = create_invoice(client, po_id, "INV-GL", "20.00").json()["id"]
    client.post(f"/invoices/{invoice_id}/match")
    approval = client.post(f"/invoices/{invoice_id}/approve").json()
    assert approval["gl_balanced"] is False
    assert Decimal(approval["gl_debit_total"]) != Decimal(approval["gl_credit_total"])


def test_duplicate_check_is_atomic_under_concurrency():
    application = create_app()
    setup = ASGIClient(application)
    po_id = create_po(setup)
    receive_po(setup, po_id, 2)

    def submit_duplicate(_: int) -> int:
        client = ASGIClient(application)
        return create_invoice(client, po_id, "INV-RACE", "20.00").status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        statuses = list(pool.map(submit_duplicate, range(4)))
    assert statuses.count(201) == 1
    assert statuses.count(409) == 3


def test_unknown_bug_switch_is_rejected():
    with pytest.raises(ValueError, match="unknown P2P_MOCK_BUGS"):
        create_app("misspelled_control")


@pytest.mark.parametrize(
    ("bug", "rule"),
    [
        ("no_match_gate", "three_way_match_gate"),
        ("no_overpay_check", "overpayment_protection"),
        ("no_inactive_gate", "inactive_vendor_gate"),
        ("no_dup_check", "duplicate_invoice_protection"),
        ("over_receipt", "excess_goods_receipt"),
        ("partial_silent", "partial_receipt_disclosure"),
        ("gl_unbalanced", "gl_balance"),
    ],
)
def test_agent_detects_each_core_defect_independently(bug: str, rule: str):
    report = execute(
        "http://localhost:8000",
        mode="adversarial",
        transport=SyncASGITransport(create_app(bug)),
        max_actions=300,
    )
    finding = next(item for item in report.adversarial if item.rule == rule)
    assert finding.status == "BREACHED"
    assert report.summary.overall_status == "FAIL"


def test_agent_detects_targeted_cumulative_overpayment_defect():
    report = execute(
        "http://localhost:8000",
        mode="adversarial",
        transport=SyncASGITransport(create_app("cumulative_overpay")),
        max_actions=300,
    )
    finding = next(item for item in report.adversarial if item.rule == "cumulative_overpayment")
    assert finding.status == "BREACHED"

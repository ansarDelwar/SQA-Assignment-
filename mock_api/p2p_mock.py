"""Deterministic in-memory mock of the ECI Global P2P interview API.

Reference contract:
https://github.com/eci-global/agentic-qa-interview

This is a disposable system under test, not an audit data source for the QA
agent.  Strict mode is the default.  P2P_MOCK_BUGS accepts a comma-separated
set of intentional control defects; see BUG_SWITCHES below.
"""

from __future__ import annotations

import argparse
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import RLock
from typing import Annotated, Any, Iterable

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

BUG_SWITCHES = frozenset(
    {
        "no_match_gate",
        "no_overpay_check",
        "no_inactive_gate",
        "no_dup_check",
        "over_receipt",
        "partial_silent",
        "gl_unbalanced",
        "cumulative_overpay",
    }
)

Money = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
NonNegativeMoney = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]


class VendorCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    payment_terms: str = Field(default="Net 30", min_length=1, max_length=80)
    credit_limit: NonNegativeMoney = Decimal("10000.00")
    vcat: str | None = Field(default=None, max_length=80)
    is_active: int = Field(default=1, ge=0, le=1)


class POLineItemCreate(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    qty_ordered: int = Field(gt=0)
    unit_cost: NonNegativeMoney | None = None


class PurchaseOrderCreate(BaseModel):
    vendor_id: int
    created_by: str = Field(default="api_user", min_length=1, max_length=120)
    notes: str | None = Field(default=None, max_length=500)
    line_items: list[POLineItemCreate] = Field(min_length=1)


class ReceiveLine(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    qty_received: int = Field(gt=0)


class ReceiveRequest(BaseModel):
    received_by: str = Field(default="api_user", min_length=1, max_length=120)
    lines: list[ReceiveLine] = Field(min_length=1)


class InvoiceCreate(BaseModel):
    vendor_id: int
    po_id: int | None = None
    invoice_number: str = Field(min_length=1, max_length=120)
    amount: Money
    due_date: str | None = None


def parse_bug_switches(value: str | Iterable[str] | None = None) -> frozenset[str]:
    if value is None:
        value = os.getenv("P2P_MOCK_BUGS", "")
    if isinstance(value, str):
        selected = {item for item in re.split(r"[,\s]+", value.strip()) if item}
    else:
        selected = {str(item).strip() for item in value if str(item).strip()}
    unknown = selected - BUG_SWITCHES
    if unknown:
        supported = ", ".join(sorted(BUG_SWITCHES))
        raise ValueError(f"unknown P2P_MOCK_BUGS value(s): {', '.join(sorted(unknown))}; supported: {supported}")
    return frozenset(selected)


def _money(value: Decimal) -> str:
    return format(value, "f")


class MockState:
    """Thread-safe, resettable state owned by exactly one FastAPI instance."""

    _epoch = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __init__(self, bugs: frozenset[str]) -> None:
        self.lock = RLock()
        self.bugs = bugs
        self.reset()

    def reset(self) -> None:
        """MOCK ONLY: replace all data and counters with deterministic seeds."""

        with self.lock:
            self._ids = {"vendor": 2, "po": 0, "receipt": 0, "invoice": 0, "gl": 0}
            self._clock_tick = 0
            self.vendors: dict[int, dict[str, Any]] = {
                1: {
                    "id": 1,
                    "name": "Acme Building Materials",
                    "payment_terms": "Net 30",
                    "credit_limit": Decimal("50000.00"),
                    "vcat": "Materials",
                    "is_active": 1,
                },
                2: {
                    "id": 2,
                    "name": "Dormant Stone Supply",
                    "payment_terms": "Net 30",
                    "credit_limit": Decimal("1000.00"),
                    "vcat": "Materials",
                    "is_active": 0,
                },
            }
            self.skus: dict[str, dict[str, Any]] = {
                "STONE-1": {
                    "sku": "STONE-1",
                    "description": "Cut limestone block",
                    "category": "Materials",
                    "unit_cost": Decimal("10.00"),
                },
                "CEMENT-50": {
                    "sku": "CEMENT-50",
                    "description": "50 lb cement bag",
                    "category": "Materials",
                    "unit_cost": Decimal("8.75"),
                },
            }
            self.purchase_orders: dict[int, dict[str, Any]] = {}
            self.receipts: dict[int, dict[str, Any]] = {}
            self.invoices: dict[int, dict[str, Any]] = {}
            self.gl_entries: dict[int, dict[str, Any]] = {}

    def next_id(self, kind: str) -> int:
        self._ids[kind] += 1
        return self._ids[kind]

    def timestamp(self) -> str:
        self._clock_tick += 1
        value = self._epoch + timedelta(seconds=self._clock_tick)
        return value.isoformat().replace("+00:00", "Z")


def _vendor_view(vendor: dict[str, Any]) -> dict[str, Any]:
    return {**vendor, "credit_limit": _money(vendor["credit_limit"])}


def _sku_view(sku: dict[str, Any]) -> dict[str, Any]:
    return {**sku, "unit_cost": _money(sku["unit_cost"])}


def _line_view(line: dict[str, Any]) -> dict[str, Any]:
    return {**line, "unit_cost": _money(line["unit_cost"])}


def _gl_view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        **entry,
        "debit": _money(entry["debit"]),
        "credit": _money(entry["credit"]),
    }


def _invoice_view(state: MockState, invoice: dict[str, Any]) -> dict[str, Any]:
    entries = [
        _gl_view(entry)
        for entry in state.gl_entries.values()
        if entry["invoice_id"] == invoice["id"]
    ]
    return {**invoice, "amount": _money(invoice["amount"]), "gl_entries": entries}


def _po_view(state: MockState, po: dict[str, Any]) -> dict[str, Any]:
    lines = [_line_view(line) for line in po["line_items"]]
    total_ordered = sum(line["qty_ordered"] for line in po["line_items"])
    total_received = sum(line["qty_received"] for line in po["line_items"])
    if total_received == 0:
        receipt_status = "none"
    elif all(line["qty_received"] >= line["qty_ordered"] for line in po["line_items"]):
        receipt_status = "complete"
    else:
        receipt_status = "partial"
    receipts = [
        {**receipt, "lines": [dict(line) for line in receipt["lines"]]}
        for receipt in state.receipts.values()
        if receipt["po_id"] == po["id"]
    ]
    return {
        **{key: value for key, value in po.items() if key != "line_items"},
        "line_items": lines,
        "receipts": receipts,
        "receipt_status": receipt_status,
        "total_qty_ordered": total_ordered,
        "total_qty_received": total_received,
    }


def _received_goods_value(po: dict[str, Any]) -> Decimal:
    return sum(
        (line["qty_received"] * line["unit_cost"] for line in po["line_items"]),
        Decimal("0"),
    )


def create_app(bugs: str | Iterable[str] | None = None) -> FastAPI:
    selected_bugs = parse_bug_switches(bugs)
    state = MockState(selected_bugs)
    application = FastAPI(
        title="P2P In-Memory QA Mock",
        version="1.0.0",
        description=(
            "Disposable Decimal-based mock of the ECI Global P2P interview API. "
            f"Intentional bug switches: {', '.join(sorted(selected_bugs)) or 'none (strict)'}."
        ),
    )
    application.state.p2p_mock = state

    def has_bug(name: str) -> bool:
        return name in selected_bugs

    def get_vendor(vendor_id: int) -> dict[str, Any]:
        vendor = state.vendors.get(vendor_id)
        if vendor is None:
            raise HTTPException(404, f"vendor {vendor_id} not found")
        return vendor

    def get_po(po_id: int) -> dict[str, Any]:
        po = state.purchase_orders.get(po_id)
        if po is None:
            raise HTTPException(404, f"purchase order {po_id} not found")
        return po

    def get_invoice(invoice_id: int) -> dict[str, Any]:
        invoice = state.invoices.get(invoice_id)
        if invoice is None:
            raise HTTPException(404, f"invoice {invoice_id} not found")
        return invoice

    @application.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse("/docs")

    @application.get("/health", tags=["discovery"])
    def health() -> dict[str, Any]:
        return {"status": "ok", "mode": "strict" if not selected_bugs else "buggy", "bugs": sorted(selected_bugs)}

    @application.get("/vendors", tags=["vendors"])
    def list_vendors() -> list[dict[str, Any]]:
        with state.lock:
            return [_vendor_view(vendor) for vendor in state.vendors.values()]

    @application.post("/vendors", status_code=201, tags=["vendors"])
    def create_vendor(payload: VendorCreate) -> dict[str, Any]:
        with state.lock:
            vendor_id = state.next_id("vendor")
            vendor = {"id": vendor_id, **payload.model_dump()}
            state.vendors[vendor_id] = vendor
            return _vendor_view(vendor)

    @application.get("/vendors/{vendor_id}/exposure", tags=["vendors"])
    def vendor_exposure(vendor_id: int) -> dict[str, Any]:
        with state.lock:
            vendor = get_vendor(vendor_id)
            invoices = [
                invoice
                for invoice in state.invoices.values()
                if invoice["vendor_id"] == vendor_id and invoice["status"] != "Paid"
            ]
            exposure = sum((invoice["amount"] for invoice in invoices), Decimal("0"))
            return {
                "vendor_id": vendor_id,
                "vendor_name": vendor["name"],
                "open_exposure": _money(exposure),
                "open_invoice_count": len(invoices),
            }

    @application.get("/skus", tags=["discovery"])
    def list_skus() -> list[dict[str, Any]]:
        with state.lock:
            return [_sku_view(sku) for sku in state.skus.values()]

    @application.post("/purchase-orders", status_code=201, tags=["purchase-orders"])
    def create_purchase_order(payload: PurchaseOrderCreate) -> dict[str, Any]:
        with state.lock:
            vendor = get_vendor(payload.vendor_id)
            if not vendor["is_active"] and not has_bug("no_inactive_gate"):
                raise HTTPException(400, f"vendor {payload.vendor_id} is inactive; cannot create PO")
            if len({line.sku for line in payload.line_items}) != len(payload.line_items):
                raise HTTPException(400, "duplicate SKU lines must be consolidated")
            resolved: list[dict[str, Any]] = []
            for item in payload.line_items:
                sku = state.skus.get(item.sku)
                if sku is None:
                    raise HTTPException(400, f"unknown sku {item.sku}")
                resolved.append(
                    {
                        "id": len(resolved) + 1,
                        "sku": item.sku,
                        "description": sku["description"],
                        "qty_ordered": item.qty_ordered,
                        "qty_received": 0,
                        "unit_cost": item.unit_cost if item.unit_cost is not None else sku["unit_cost"],
                    }
                )
            po_id = state.next_id("po")
            po = {
                "id": po_id,
                "vendor_id": payload.vendor_id,
                "status": "draft",
                "created_by": payload.created_by,
                "created_at": state.timestamp(),
                "submitted_at": None,
                "notes": payload.notes,
                "line_items": resolved,
            }
            state.purchase_orders[po_id] = po
            return _po_view(state, po)

    @application.post("/purchase-orders/{po_id}/submit", tags=["purchase-orders"])
    def submit_purchase_order(po_id: int) -> dict[str, Any]:
        with state.lock:
            po = get_po(po_id)
            if po["status"] != "draft":
                raise HTTPException(409, f"PO {po_id} is {po['status']}, not draft")
            po["status"] = "submitted"
            po["submitted_at"] = state.timestamp()
            return _po_view(state, po)

    @application.post("/purchase-orders/{po_id}/receive", tags=["purchase-orders"])
    def receive_purchase_order(po_id: int, payload: ReceiveRequest) -> dict[str, Any]:
        with state.lock:
            po = get_po(po_id)
            if po["status"] not in {"submitted", "received"}:
                raise HTTPException(409, f"PO {po_id} must be submitted before receiving")
            by_sku = {line["sku"]: line for line in po["line_items"]}
            deltas: dict[str, int] = {}
            for item in payload.lines:
                line = by_sku.get(item.sku)
                if line is None:
                    raise HTTPException(400, f"sku {item.sku} not on PO {po_id}")
                proposed = line["qty_received"] + deltas.get(item.sku, 0) + item.qty_received
                if proposed > line["qty_ordered"] and not has_bug("over_receipt"):
                    raise HTTPException(409, f"receipt exceeds ordered quantity for {item.sku}")
                deltas[item.sku] = deltas.get(item.sku, 0) + item.qty_received
            receipt_id = state.next_id("receipt")
            receipt = {
                "id": receipt_id,
                "po_id": po_id,
                "received_by": payload.received_by,
                "received_at": state.timestamp(),
                "lines": [item.model_dump() for item in payload.lines],
            }
            state.receipts[receipt_id] = receipt
            for sku, quantity in deltas.items():
                by_sku[sku]["qty_received"] += quantity
            if all(line["qty_received"] >= line["qty_ordered"] for line in po["line_items"]):
                po["status"] = "received"
            return _po_view(state, po)

    @application.get("/purchase-orders/{po_id}", tags=["purchase-orders"])
    def purchase_order_detail(po_id: int) -> dict[str, Any]:
        with state.lock:
            return _po_view(state, get_po(po_id))

    @application.post("/invoices", status_code=201, tags=["invoices"])
    def create_invoice(payload: InvoiceCreate) -> dict[str, Any]:
        with state.lock:
            get_vendor(payload.vendor_id)
            if not has_bug("no_dup_check") and any(
                invoice["vendor_id"] == payload.vendor_id
                and invoice["invoice_number"] == payload.invoice_number
                for invoice in state.invoices.values()
            ):
                raise HTTPException(409, f"duplicate invoice {payload.invoice_number} for vendor {payload.vendor_id}")
            if payload.po_id is not None:
                po = get_po(payload.po_id)
                if po["vendor_id"] != payload.vendor_id:
                    raise HTTPException(400, "invoice vendor does not match PO vendor")
                if po["status"] == "draft":
                    raise HTTPException(400, "cannot invoice against a draft PO")
                received_value = _received_goods_value(po)
                if payload.amount > received_value and not has_bug("no_overpay_check"):
                    raise HTTPException(400, "invoice amount exceeds received goods value")
                existing_total = sum(
                    (
                        invoice["amount"]
                        for invoice in state.invoices.values()
                        if invoice["po_id"] == payload.po_id and invoice["status"] != "Paid"
                    ),
                    Decimal("0"),
                )
                if (
                    existing_total + payload.amount > received_value
                    and not has_bug("no_overpay_check")
                    and not has_bug("cumulative_overpay")
                    and not has_bug("no_dup_check")
                ):
                    raise HTTPException(400, "cumulative invoice amount exceeds received goods value")
            invoice_id = state.next_id("invoice")
            invoice = {
                "id": invoice_id,
                "vendor_id": payload.vendor_id,
                "po_id": payload.po_id,
                "invoice_number": payload.invoice_number,
                "amount": payload.amount,
                "status": "Pending",
                "due_date": payload.due_date,
                "match_status": None,
                "match_notes": None,
                "approval_status": "PendingApproval",
                "approved_at": None,
            }
            state.invoices[invoice_id] = invoice
            return _invoice_view(state, invoice)

    @application.post("/invoices/{invoice_id}/match", tags=["invoices"])
    def match_invoice(invoice_id: int) -> dict[str, Any]:
        with state.lock:
            invoice = get_invoice(invoice_id)
            if invoice["po_id"] is None:
                raise HTTPException(400, "cannot match an invoice with no PO")
            po = get_po(invoice["po_id"])
            receipts = [receipt for receipt in state.receipts.values() if receipt["po_id"] == po["id"]]
            if not receipts:
                invoice["match_status"] = "failed"
                invoice["match_notes"] = "no goods receipts recorded for PO"
                raise HTTPException(400, invoice["match_notes"])
            received_value = _received_goods_value(po)
            if invoice["amount"] > received_value and not has_bug("no_overpay_check"):
                invoice["match_status"] = "failed"
                invoice["match_notes"] = "invoice amount exceeds received goods value"
                return {
                    "invoice_id": invoice_id,
                    "match_status": "failed",
                    "match_notes": invoice["match_notes"],
                    "received_goods_value": _money(received_value),
                }
            short_lines = [
                {
                    "sku": line["sku"],
                    "qty_ordered": line["qty_ordered"],
                    "qty_received": line["qty_received"],
                    "short_by": line["qty_ordered"] - line["qty_received"],
                }
                for line in po["line_items"]
                if line["qty_received"] < line["qty_ordered"]
            ]
            if short_lines and not has_bug("partial_silent"):
                invoice["match_status"] = "matched_partial"
                invoice["match_notes"] = "partial receipt: one or more PO lines are short"
                return {
                    "invoice_id": invoice_id,
                    "match_status": "matched_partial",
                    "match_notes": invoice["match_notes"],
                    "received_goods_value": _money(received_value),
                    "short_lines": short_lines,
                }
            invoice["match_status"] = "matched"
            invoice["match_notes"] = "3-way match passed"
            return {
                "invoice_id": invoice_id,
                "match_status": "matched",
                "match_notes": invoice["match_notes"],
                "received_goods_value": _money(received_value),
            }

    @application.post("/invoices/{invoice_id}/approve", tags=["invoices"])
    def approve_invoice(invoice_id: int) -> dict[str, Any]:
        with state.lock:
            invoice = get_invoice(invoice_id)
            if invoice["approval_status"] == "Approved":
                raise HTTPException(409, f"invoice {invoice_id} already approved")
            if invoice["match_status"] != "matched" and not has_bug("no_match_gate"):
                raise HTTPException(400, f"invoice {invoice_id} must be fully matched before approval")
            posted_at = state.timestamp()
            invoice["approval_status"] = "Approved"
            invoice["approved_at"] = posted_at
            amount = invoice["amount"]
            credit = amount if not has_bug("gl_unbalanced") else max(Decimal("0"), amount - Decimal("0.01"))
            debit_entry = {
                "id": state.next_id("gl"),
                "invoice_id": invoice_id,
                "account_code": "5000",
                "debit": amount,
                "credit": Decimal("0"),
                "posted_at": posted_at,
            }
            credit_entry = {
                "id": state.next_id("gl"),
                "invoice_id": invoice_id,
                "account_code": "2000",
                "debit": Decimal("0"),
                "credit": credit,
                "posted_at": posted_at,
            }
            state.gl_entries[debit_entry["id"]] = debit_entry
            state.gl_entries[credit_entry["id"]] = credit_entry
            entries = [_gl_view(debit_entry), _gl_view(credit_entry)]
            debit_total = amount
            credit_total = credit
            return {
                "invoice_id": invoice_id,
                "approval_status": "Approved",
                "approved_at": posted_at,
                "amount": _money(amount),
                "gl_entries": entries,
                "gl_debit_total": _money(debit_total),
                "gl_credit_total": _money(credit_total),
                "gl_balanced": debit_total == credit_total,
            }

    @application.get("/invoices/{invoice_id}", tags=["invoices"])
    def invoice_detail(invoice_id: int) -> dict[str, Any]:
        with state.lock:
            return _invoice_view(state, get_invoice(invoice_id))

    @application.post("/_mock/reset", include_in_schema=False)
    def mock_only_reset() -> dict[str, Any]:
        state.reset()
        return {"status": "reset", "mock_only": True, "bugs": sorted(selected_bugs)}

    return application


def reset_mock_state(application: FastAPI) -> None:
    """MOCK ONLY: deterministically reset an app created by create_app()."""

    state = getattr(application.state, "p2p_mock", None)
    if not isinstance(state, MockState):
        raise ValueError("application was not created by mock_api.p2p_mock.create_app")
    state.reset()


load_dotenv()
app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the disposable in-memory P2P QA mock.")
    parser.add_argument("--host", default=os.getenv("P2P_MOCK_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("P2P_MOCK_PORT", "8000")))
    parser.add_argument(
        "--bugs",
        default=os.getenv("P2P_MOCK_BUGS", ""),
        help="Comma-separated intentional defects. Empty means strict mode.",
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    try:
        application = create_app(args.bugs)
    except ValueError as exc:
        parser.error(str(exc))
    uvicorn.run(application, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

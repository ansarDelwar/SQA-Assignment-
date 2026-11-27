# P2P mock API

`p2p_mock.py` is a disposable, in-memory FastAPI system under test modeled on the
[ECI Global agentic QA interview fixture](https://github.com/eci-global/agentic-qa-interview).
It mirrors the fixture's integer IDs and primary request/response field names,
while using `Decimal` internally and decimal strings over HTTP.

The mock starts in strict mode and deterministically seeds one active vendor, one
inactive vendor, and two discoverable SKUs. All transactional data is isolated to
the current process. Restarting or resetting a process discards it.

## Run strict and buggy instances

From the repository root, run strict mode on port 8000:

```powershell
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8000
```

Run a separate intentionally buggy instance on port 8001:

```powershell
$env:P2P_MOCK_BUGS = "no_overpay_check,gl_unbalanced"
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8001
```

Each process has independent memory. `P2P_MOCK_PORT` and `P2P_MOCK_HOST` provide
environment defaults; `--port` and `--host` override them. Remove the bugs value
for later strict runs with `Remove-Item Env:P2P_MOCK_BUGS`.

Supported comma-separated `P2P_MOCK_BUGS` values:

| Switch | Intentional behavior |
| --- | --- |
| `no_match_gate` | Approval accepts an invoice that has not fully matched. |
| `no_overpay_check` | An invoice may exceed received-goods value. |
| `no_inactive_gate` | A PO may be created for an inactive vendor. |
| `no_dup_check` | Same-vendor duplicate invoice numbers are accepted. |
| `over_receipt` | Cumulative receipts may exceed ordered quantity. |
| `partial_silent` | A partial receipt is reported as a clean match. |
| `gl_unbalanced` | Approval posts a credit one cent below the debit. |
| `cumulative_overpay` | Individually valid invoices may cumulatively exceed the received value on one PO. |

Unknown switches fail at startup so misspellings cannot silently produce strict
behavior.

## Reset and observation

Tests should call `reset_mock_state(app)`. A running mock can be reset with
`POST /_mock/reset`; that helper is deliberately excluded from OpenAPI and must
never be treated as a production endpoint. `GET /purchase-orders/{id}` exposes
line-level ordered/received quantities and receipt records. Approval and
`GET /invoices/{id}` expose invoice-linked journal lines.

The expected public endpoint list alone cannot prove every non-mutation. It has
no PO collection, invoice collection, receipt-detail endpoint, journal
collection, or immutable audit log. A server could insert an orphan PO or
invoice and still return an error, post an unreturned journal side effect, or
create duplicate receipt records without making those writes enumerable.
Exposure and detail reads provide useful indirect evidence, but they are not a
general audit trail. This mock intentionally exposes enough state to exercise
the judge; the QA agent must still mark missing target evidence `INCONCLUSIVE`
instead of assuming this mock's visibility exists elsewhere.

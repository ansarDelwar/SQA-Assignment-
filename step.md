# P2P QA runbook

Use only disposable mock/test data for mutation modes. Discovery is read-only; `happy`, `adversarial`, `stress`, and `all` create business records. The mock is in-memory and resets when its server process stops. Do not close an unknown process merely because it owns a preferred port—choose another verified-free port.

## 1. Install in a virtual environment

Windows PowerShell:

```powershell
Set-Location "C:\path\to\Interview Challenge QA"
py -3.11 -m venv .venv
& ".\.venv\Scripts\python.exe" -m pip install -e ".[dev]"
& ".\.venv\Scripts\python.exe" -m p2p_qa --help
```

Windows `cmd.exe`:

```bat
cd /d "C:\path\to\Interview Challenge QA"
py -3.11 -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m p2p_qa --help
```

macOS/Linux:

```bash
cd "/path/to/Interview Challenge QA"
python3.11 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/python -m p2p_qa --help
```

## 2. Start strict and buggy mocks

Verify ports in PowerShell before starting servers:

```powershell
Get-NetTCPConnection -LocalPort 8100,8101 -State Listen -ErrorAction SilentlyContinue
```

An empty result means neither port currently has a listener. In separate server windows:

```powershell
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8100
```

```powershell
$env:P2P_MOCK_BUGS = "no_overpay_check,gl_unbalanced"
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8101
```

For `cmd.exe`, use `set P2P_MOCK_BUGS=no_overpay_check,gl_unbalanced`. For macOS/Linux:

```bash
.venv/bin/python mock_api/p2p_mock.py --port 8100
P2P_MOCK_BUGS=no_overpay_check,gl_unbalanced .venv/bin/python mock_api/p2p_mock.py --port 8101
```

Open `http://localhost:8100/docs` to inspect Swagger. Stop only the server window you started, normally with Ctrl+C. `POST /_mock/reset` exists only on this rehearsal mock and is intentionally absent from OpenAPI.

## 3. Discover and run

PowerShell examples:

```powershell
& ".\.venv\Scripts\python.exe" -m p2p_qa discover --base-url http://localhost:8100
& ".\.venv\Scripts\python.exe" -m p2p_qa run --mode happy --base-url http://localhost:8100 --report reports\strict-happy.json --html-report reports\strict-happy.html
& ".\.venv\Scripts\python.exe" -m p2p_qa run --mode adversarial --base-url http://localhost:8100 --max-actions 250 --report reports\strict-controls.json --html-report reports\strict-controls.html
& ".\.venv\Scripts\python.exe" -m p2p_qa run --mode stress --base-url http://localhost:8100 --stress-count 50 --seed 41 --confirm-stress-target --max-actions 500 --report reports\strict-stress.json --html-report reports\strict-stress.html
& ".\.venv\Scripts\python.exe" -m p2p_qa run --mode all --base-url http://localhost:8101 --stress-count 50 --seed 41 --confirm-stress-target --max-actions 800 --report reports\buggy-all.json --html-report reports\buggy-all.html
```

The seed controls scenario generation, not server IDs or time. Stress refuses to execute without `--confirm-stress-target`. The shared `--max-actions` budget includes discovery and every selected mode; exhaustion never causes an automatic increase and partial evidence remains in the report.

Render an existing JSON report without contacting an API:

```powershell
& ".\.venv\Scripts\python.exe" -m p2p_qa render-report reports\strict-controls.json --output reports\strict-controls-offline.html
Start-Process reports\strict-controls-offline.html
```

On macOS use `open reports/strict-controls-offline.html`; on Linux use the available browser launcher such as `xdg-open`. Use the report's **Print / Save as PDF** button or the browser print dialog. JSON and HTML paths must differ.

## 4. Test and interpret

```powershell
& ".\.venv\Scripts\python.exe" -m pytest
```

Exit codes have fixed precedence:

- `0`: no demonstrated failure; uncertainty is allowed unless requested otherwise.
- `1`: happy-path failure, control breach, or stress violation.
- `2`: runtime/verification error when no demonstrated failure exists.
- `3`: inconclusive evidence with `--fail-on-inconclusive`, when neither `1` nor `2` applies.

`HELD` needs both the attempted prohibited action and adequate business-state evidence. `BREACHED` means a forbidden transition or financial mismatch was observed. `INCONCLUSIVE` means necessary evidence was unavailable or a policy is target-specific. `ERROR` means verification itself failed. A 4xx alone is never enough for `HELD`, and a 5xx/timeout is never proof that a financial control held or failed.

For one finding, inspect its setup steps, the adversarial request assertion, before/after observations, deterministic assertions, and final explanation in that order. Optional LLM text is labelled advisory and cannot alter the status.

## 5. Interview API and troubleshooting

To target the interviewer API, start it according to its repository instructions, verify its port, then change only `--base-url`. Do not run the mock and interviewer service on the same port. Do not claim the interviewer API passed unless that live process was tested.

- No OpenAPI: discovery records the limitation and mutation payloads are not guessed.
- No SKU/usable ID: dependent workflows are `INCONCLUSIVE` and inspected sources are listed.
- No journal lines: GL checks are `INCONCLUSIVE`, not unbalanced or held.
- Port already in use: select another free local port; do not terminate the owner unless it is your process.
- Budget exhausted: increase `--max-actions` explicitly only after reviewing the intended scope.
- Report is inconclusive: inspect discovery limitations and evidence visibility before treating it as a defect.
- Optional LLM unavailable: leave `OPENAI_API_KEY` or `OPENAI_MODEL` unset; the deterministic fallback remains fully functional.

The deeper race probes use two local workers and verify final state, but they are not distributed-concurrency or performance tests. Production use would additionally need a dedicated tenant, least-privilege authentication, idempotency/correlation keys, cleanup, rate limits, immutable audit records, encrypted artifact storage, and target-specific tax/currency/tolerance policies.

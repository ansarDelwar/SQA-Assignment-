# P2P QA Agent

An evidence-driven QA agent for Purchase-to-Pay (P2P) APIs. It discovers an API's OpenAPI contract at runtime, finds safe seed data, and runs an exact-boundary happy path. It then attacks the financial controls, can generate seeded stress scenarios, and judges every result with deterministic `Decimal` arithmetic. Results are written as schema-validated JSON and standalone HTML reports.

For a visual, step-by-step walkthrough, open **[workflow.html](workflow.html)** in a browser. It works offline and loads nothing from the internet.

## Contents

- [At a glance](#at-a-glance)
- [Quick start](#quick-start)
- [Running against a target](#running-against-a-target)
- [Command reference](#command-reference)
- [How it works](#how-it-works)
- [Verdicts and exit codes](#verdicts-and-exit-codes)
- [Optional LLM boundary](#optional-llm-boundary)
- [Safety controls](#safety-controls)
- [Tests and fault injection](#tests-and-fault-injection)
- [Project layout](#project-layout)
- [Known limitations](#known-limitations)
- [Known issues](#known-issues)
- [Repository profile](#repository-profile)
- [Assessment tasks](#assessment-tasks)
- [Grading rubric](#grading-rubric)
- [Submission summary](#submission-summary)
- [Facts not verified](#facts-not-verified)

## At a glance

| Item | Value |
| --- | --- |
| Language | Python 3.11+ (no TypeScript) |
| Package | `p2p-qa` 0.1.0, console scripts `p2p-qa` and `p2p-demo-api` |
| Size | About 6,970 Python source lines: 5,142 application and mock code, 1,827 tests |
| Tests | 105 collected test cases; all run offline with no live model calls |
| Modes | `discover` (read-only), `happy`, `adversarial`, `stress`, `all` |
| Verdicts | `HELD`, `BREACHED`, `INCONCLUSIVE`, `ERROR` |
| LLM | Optional and advisory only (OpenAI Responses API); it can never set a verdict |
| CI | Not configured |

## Quick start

Python 3.11 or newer is required.

Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
python -m pytest
```

macOS/Linux:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev]'
cp .env.example .env
python -m pytest
```

To turn on the optional LLM reasoning, install the `llm` extra (`pip install -e ".[dev,llm]"`). Then set both `OPENAI_API_KEY` and `OPENAI_MODEL` in `.env`. No model name is hard-coded. With either value unset, the deterministic fallback is used and everything still works.

`.env.example` lists every setting:

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | Optional LLM; both are required to enable it |
| `P2P_DEMO_PROFILE` | Behavior of the bundled demo API: `secure`, `vulnerable-overpayment`, `vulnerable-gl`, `vulnerable-all` |
| `P2P_MOCK_HOST`, `P2P_MOCK_PORT` | Defaults for the in-memory mock API |
| `P2P_MOCK_BUGS` | Comma-separated defect switches for the mock; empty means strict mode |

## Running against a target

Mutation modes (`happy`, `adversarial`, `stress`, `all`) create business records. Use them only against a mock, a disposable environment, or an explicitly approved test tenant. Discovery is read-only.

### Option A: the bundled mock API (recommended for rehearsal)

`mock_api/p2p_mock.py` is an in-memory FastAPI service shaped like the reference fixture. It seeds one active vendor, one inactive vendor and two SKUs. Each process has its own memory, and restarting the process resets it.

```powershell
# Strict instance
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8100

# Intentionally buggy instance (separate window)
$env:P2P_MOCK_BUGS = "no_overpay_check,gl_unbalanced"
& ".\.venv\Scripts\python.exe" mock_api\p2p_mock.py --port 8101
```

On `cmd.exe`, use `set P2P_MOCK_BUGS=...`. On macOS/Linux, use `P2P_MOCK_BUGS=... .venv/bin/python mock_api/p2p_mock.py --port 8101`. Swagger UI is at `http://localhost:8100/docs`. `POST /_mock/reset` exists only on this mock and is deliberately left out of OpenAPI.

### Option B: the bundled demo API

```powershell
p2p-demo-api --port 8000 --profile secure
p2p-demo-api --port 8001 --profile vulnerable-all
```

`--profile` defaults to `P2P_DEMO_PROFILE`, or `secure` when that is unset.

### Option C: the reference interview fixture

The primary system under test is the public [agentic QA interview fixture](https://github.com/eci-global/agentic-qa-interview). Keep it in a separate checkout with its own virtual environment, run `seed_database.py`, then run `api.py`. It serves at `http://localhost:8000`. Re-run `seed_database.py` between mutation runs to reset its state.

The agent must rediscover paths, schemas, identifier types and field names at runtime. It never reads the fixture's database or source code as evidence.

### Run the agent

```powershell
python -m p2p_qa discover --base-url http://localhost:8100
python -m p2p_qa run --mode happy --base-url http://localhost:8100 --report reports\strict-happy.json --html-report reports\strict-happy.html
python -m p2p_qa run --mode adversarial --base-url http://localhost:8100 --max-actions 250 --report reports\strict-controls.json
python -m p2p_qa run --mode stress --base-url http://localhost:8100 --stress-count 50 --seed 41 --confirm-stress-target --max-actions 500 --report reports\strict-stress.json
python -m p2p_qa run --mode all --base-url http://localhost:8101 --stress-count 50 --seed 41 --confirm-stress-target --max-actions 800 --report reports\buggy-all.json --html-report reports\buggy-all.html
python -m p2p_qa render-report reports\strict-controls.json --output reports\strict-controls-offline.html
```

Against the buggy instance, the `all` run should report breaches and exit with code `1`.

## Command reference

### `p2p-qa discover`

Fetches OpenAPI and safe seed data without changing anything. Options: `--base-url` (default `http://localhost:8000`), `--timeout`, `--max-actions`, `--allow-nonlocal`, `--verbose`.

### `p2p-qa run`

| Option | Default | Meaning |
| --- | --- | --- |
| `--base-url` | `http://localhost:8000` | Target API origin |
| `--mode` | `all` | `happy`, `adversarial`, `stress`, or `all` |
| `--report` | `reports/qa-report.json` | JSON report path |
| `--html-report` | none | Optional HTML report; must differ from the JSON path |
| `--timeout` | `10.0` | Per-request timeout in seconds |
| `--max-actions` | `100` | One shared HTTP budget for discovery plus every selected mode; never raised automatically |
| `--seed` | none | Seeds stress-scenario generation |
| `--stress-count` | `50` | Number of stress scenarios |
| `--confirm-stress-target` | off | Required before stress runs; confirms the target is disposable |
| `--fail-on-inconclusive` | off | Exit with code `3` when the overall result is `INCONCLUSIVE` |
| `--allow-nonlocal` | off | Permit a non-loopback target |
| `--verbose` | off | Also print the full report JSON |

### `p2p-qa render-report <json> [--output <html>]`

Re-renders a saved JSON report as HTML without contacting any API. The report is validated before rendering.

## How it works

The full diagram is in [workflow.html](workflow.html).

1. **CLI** ([cli.py](src/p2p_qa/cli.py)) loads `.env`, validates options, and calls `execute()`.
2. **Run setup** ([runner.py](src/p2p_qa/runner.py)) creates a run ID of the form `qa-<UTC timestamp>-<6 hex>`, seeds the generator, and selects the reasoner. The reasoner is the OpenAI one if configured, otherwise the deterministic fallback.
3. **HTTP guard** ([client.py](src/p2p_qa/client.py)). Every request goes through `ApiClient`, which locks the target origin, refuses redirects and enforces the shared action budget. It also keeps exact `Decimal` JSON numbers and records redacted evidence.
4. **Discovery** ([schema.py](src/p2p_qa/schema.py)):
   - Fetches `GET /openapi.json` and stores its SHA-256 hash.
   - Resolves local `$ref` values and indexes the operations.
   - Probes only safe `GET` endpoints whose required values come from schema defaults, examples, enums or IDs observed earlier.
   - Searches the schemas and responses for SKU and item identifiers.
5. **Happy path** ([agents.py](src/p2p_qa/agents.py), `ExplorationAgent`):
   1. Pick an active vendor and read its baseline exposure.
   2. Create, submit and receive a purchase order.
   3. Re-read the received value.
   4. Invoice at exactly that value, then match and approve the invoice.
   5. Check four assertions, plus the GL balance of the approved invoice:
      - `receipt_quantity_equals_intended`
      - `invoice_equals_observed_received_value`
      - `exposure_delta_equals_invoice`
      - `invoice_is_approved`

      The happy path is `PASS` only when all four assertions hold and the GL is balanced. It is `FAIL` when any assertion is false or the GL is breached. Otherwise it is `INCONCLUSIVE`, or `ERROR` if a step errored.
6. **Adversarial controls** (`AdversarialAgent`). Seven core controls, each run in its own freshly set-up scenario:
   - approval without a match
   - cumulative excess receipt
   - overpayment, one cent above the received value
   - an inactive vendor
   - partial-receipt disclosure
   - a duplicate invoice
   - GL balance
7. **Deeper probes** ([deep.py](src/p2p_qa/deep.py), `DeepProbeAgent`). These run after the core controls unless the budget ran out. There are ten:
   - cumulative overpayment
   - repeated approval
   - concurrent approval
   - concurrent receipts
   - vendor mismatch
   - duplicate-number normalization
   - invalid invoice amounts
   - invalid quantities
   - receipt before submission
   - exact-decimal handling
8. **Stress** ([stress.py](src/p2p_qa/stress.py), `StressAgent`). Runs only with `--confirm-stress-target`. Each seeded scenario picks:
   - an ordered quantity from 1 to 5
   - a unit price of 0.10, 1.25, 8.75 or 10.00
   - a zero, partial or full receipt
   - an invoice category: below, exact, one cent above, proportionally above, or zero

   The report keeps counts of requested, started, completed, incomplete, uncertain, errored and violated scenarios.
9. **Judge** ([judge.py](src/p2p_qa/judge.py), `InvariantJudge`). Does every monetary calculation and assigns every verdict using `Decimal`. Model text cannot override it.
10. **Report** ([reporting.py](src/p2p_qa/reporting.py)):
    - Builds the summary.
    - Checks the payload against the JSON Schema generated from the Pydantic models.
    - Writes the JSON report and optional HTML, and prints a terminal table.
    - Returns the exit code.

**Evidence recorded per HTTP step:** purpose, timestamp, sanitized request and response, duration, expectation, observation, interpretation, assertions, attempt number and verdict.

## Verdicts and exit codes

| Verdict | Meaning |
| --- | --- |
| `HELD` | The prohibited action was rejected (HTTP 4xx) **and** the observable business state did not change. A 4xx alone is never enough. |
| `BREACHED` | A forbidden transition or financial mismatch was observed. This takes precedence even if another observation failed. |
| `INCONCLUSIVE` | The evidence needed to decide was unavailable, or the policy is target-specific. |
| `ERROR` | Verification itself failed (timeout, 5xx, transport or runner error). This never counts as proof either way. |

**Calculations:**

- Received value = `sum(received_quantity × agreed_unit_price)`, calculated with `Decimal`.
- The overpayment attack uses the received value plus one cent. The happy path invoices at exactly the received value.
- A GL control is `HELD` only when one unambiguous journal, scoped to the invoice, has total debits equal to total credits, and both equal the invoice amount.

**Overall result:** `FAIL` beats `ERROR`, which beats `INCONCLUSIVE`, which beats `PASS`. Skipped modes don't lower the result.

| Exit code | When |
| --- | --- |
| `1` | Happy-path failure, control breach, or stress violation |
| `2` | Runtime or verification error, with no demonstrated failure |
| `3` | `INCONCLUSIVE` when `--fail-on-inconclusive` is set, and neither `1` nor `2` applies |
| `0` | Otherwise |

HTML rendering never changes the exit code.

## Optional LLM boundary

Implemented in [llm.py](src/p2p_qa/llm.py). The model is used for four things:

- proposing a workflow plan
- reading operation schemas through a single read-only tool
- proposing payload repairs after a 4xx validation error
- writing short explanations of evidence

**Limits:**

- **Call budget:** at most 4 model calls per run.
- **Output:** at most 800 output tokens per call.
- **Requests:** 10-second timeout, no retries, and `store=False` on every request.
- **Tool:** one strict function tool, `inspect_operation(index)`, which returns local schema metadata only. The model gets no shell and no network access.
- **Repairs:** at most two per request. Rule-based repair is tried first. Model proposals are projected through the discovered schema, so unknown fields are dropped.
- **Untrusted input:** the model is told to treat all API text as data, never as instructions.

If any model call fails or the budget runs out, the deterministic fallback takes over. Model explanations are added to findings as advisory text only.

## Safety controls

- **Target:** only loopback targets are allowed by default; others need `--allow-nonlocal`. The origin is checked exactly.
- **Request paths:** must be root-relative. Absolute URLs, path escapes and fragments are rejected before the budget is spent or anything is sent.
- **Requests:** redirects are recorded but never followed. Every request has a timeout, and one shared action budget is enforced under a lock.
- **Secrets:** sensitive keys and headers are redacted, and recognizable credentials are scrubbed from free text in evidence.
- **Stress:** refuses to run without `--confirm-stress-target`.
- **Discovery without OpenAPI:** limits itself to documented safe `GET` behavior and never invents mutation payloads.
- **Unsupported schemas:** ambiguous schema composition, external `$ref` values and advanced conditional schemas fail closed with an explicit limitation.

## Tests and fault injection

```powershell
python -m pytest
```

All tests are offline:

- HTTP goes through `httpx.MockTransport` or in-process ASGI transports.
- An autouse fixture in [tests/conftest.py](tests/conftest.py) removes `OPENAI_API_KEY` and `OPENAI_MODEL`.
- A stub reasoner stands in for the model.

| Test file | Covers |
| --- | --- |
| `test_judge.py` | Verdict rules, Decimal boundaries, GL scoping; model text cannot change verdicts |
| `test_workflow.py` | Happy-path, adversarial and combined runs against a mock transport |
| `test_demo_api.py` | Bundled demo API: secure and vulnerable profiles, idempotency, concurrency |
| `test_p2p_mock.py` | Mock API rules, and that the agent detects each defect switch on its own |
| `test_http_client.py` | URL safety, redirects, redaction, precision, atomic action budget |
| `test_schema_payloads.py` | `$ref` resolution, safe GET probing, payload synthesis and repair |
| `test_recovery_security.py` | Two-repair limit, recovery from schema changes, redaction |
| `test_reporting.py` | Report round trip, JSON Schema checks, exit codes, HTML escaping, CLI |
| `test_stress.py` | Seed reproducibility, the confirmation gate, budget exhaustion |

Defect switches for the mock API (`P2P_MOCK_BUGS`):

| Switch | Intentional defect | Control expected to report `BREACHED` |
| --- | --- | --- |
| `no_match_gate` | Approval accepts an unmatched invoice | three-way match gate |
| `no_overpay_check` | Invoice may exceed the received value | overpayment protection |
| `no_inactive_gate` | PO allowed for an inactive vendor | inactive vendor |
| `no_dup_check` | Duplicate invoice numbers accepted | duplicate invoice |
| `over_receipt` | Receipts may exceed the ordered quantity | excess goods receipt |
| `partial_silent` | Partial receipt reported as a clean match | partial-receipt disclosure |
| `gl_unbalanced` | Credit posted one cent below the debit | GL balance |
| `cumulative_overpay` | Valid invoices add up to more than the received value | cumulative overpayment |

The demo API profiles `vulnerable-overpayment`, `vulnerable-gl` and `vulnerable-all` provide the same kind of injected defects for the bundled demo service.

## Project layout

```text
src/p2p_qa/
  cli.py         Typer CLI: discover, run, render-report
  runner.py      execute(): orchestrates discovery and modes, builds the report
  client.py      ApiClient: origin lock, budget, no redirects, redacted evidence
  schema.py      SchemaExplorer: OpenAPI discovery, safe GET probes, identifiers
  payloads.py    PayloadFactory: schema-driven payload synthesis and repair
  agents.py      AdaptiveRequester, ExplorationAgent (happy path), AdversarialAgent
  deep.py        DeepProbeAgent: ten deeper probes
  stress.py      StressAgent: seeded scenario generation
  judge.py       InvariantJudge: deterministic Decimal verdicts
  llm.py         Reasoner protocol, LocalReasoner fallback, OpenAIReasoner
  models.py      Pydantic report models (extra fields forbidden)
  reporting.py   Summary, JSON Schema validation, JSON/HTML writers, exit codes
  utils.py       Decimal parsing, sanitizing, URL checks
src/p2p_demo/    Bundled demo API with secure and vulnerable profiles
mock_api/        In-memory mock API with defect switches
tests/           Offline pytest suite
reports/         Sample reports
docs/            ARCHITECTURE.md, IMPLEMENTATION_CHECKLIST.md
step.md          Step-by-step runbook
workflow.html    Visual workflow and full details
```

## Known limitations

- An API that exposes no valid SKU through OpenAPI or safe GET data can't be mutated safely; dependent tests are `INCONCLUSIVE`.
- A rejected request without observable before and after state can't prove that nothing changed.
- GL balance can't be proven without journal lines.
- Mutation without OpenAPI is refused until an operator supplies a reviewed endpoint and schema profile.
- Authentication is target-specific and isn't inferred.
- The reference fixture stores money as floats; the agent keeps its own arithmetic exact but can't recover precision the API has already lost.
- Pagination, asynchronous processing, eventual consistency, tax and freight tolerances, currency conversion and PO change orders need target-specific policies.
- Stress is functional boundary exploration, not a load test. Only the deeper probes run small two-worker races.
- Reports can prove only what public endpoints expose; missing visibility stays `INCONCLUSIVE`.

## Known issues

1. **A wrong-shaped LLM plan crashes the run.** `OpenAIReasoner.plan` ([llm.py](src/p2p_qa/llm.py)) accepts any JSON list. `HappyPathReport.plan` ([models.py](src/p2p_qa/models.py)) requires a list of objects, and `execute()` only catches `ActionLimitExceeded`. So a recorded model output such as `["vendor", "purchase_order"]` raises a pydantic `ValidationError`, and no report is written. This was reproduced offline with a stub client.
2. **The console-script smoke test needs an install.** `test_installed_module_and_console_script_help_smoke` passes only after `pip install -e ".[dev]"` in this folder's virtual environment. Without the install, 104 of 105 tests pass when run with `PYTHONPATH=src`.
3. **Some docs describe work that isn't built.** They describe typed LLM proposals and a single deterministic action gate, but neither exists in code. Those items are still unchecked in [docs/IMPLEMENTATION_CHECKLIST.md](docs/IMPLEMENTATION_CHECKLIST.md). Today, model repairs are constrained by schema projection plus the `ApiClient` checks.

## Repository profile

Verified on 2026-11-27.

| Capability | Status | Evidence |
| --- | --- | --- |
| API testing | Implemented (core) | `client.py`, `schema.py`, `agents.py`, `deep.py` |
| Deterministic scoring | Implemented (a verdict scheme, not a graded rubric) | `judge.py`, `reporting.py` (`summarize`, `exit_code`) |
| Automated regression | Implemented locally | `tests/` (105 cases), `mock_api/p2p_mock.py`, `src/p2p_demo/app.py` |
| Agent tool calls | Implemented, not tested | `llm.py`: the `inspect_operation` tool and the 4-call budget; no test references this code |
| LLM evaluation | Partial | Model output is advisory and isn't scored; `test_judge.py` checks that model text can't change verdicts |
| Datasets | Fixtures only | Mock OpenAPI in `tests/conftest.py`; recorded reports in `reports/` |
| RAG validation | Absent | No retrieval, embedding or vector code |
| CI execution | Absent | No CI configuration |
| Typed LLM proposals and action gate | Planned only | `docs/IMPLEMENTATION_CHECKLIST.md` |

**How the size was counted.** Lines are counted with Python's `tokenize` module. A line counts when it holds a code token, so blank and comment-only lines are excluded. Docstrings make up 58 of the counted lines. There are no generated or vendored files.

| Scope | Lines |
| --- | --- |
| `src/` and `mock_api/` | 5,142 |
| `tests/` | 1,827 |
| **Python total** | **6,969** |
| TypeScript | 0 |

**History.** This folder has no commits yet. The code comes from an earlier repository whose Git history begins on 2026-10-05: two commits through 2026-10-12, plus uncommitted work dated around 2026-10-16. That history wasn't copied here. A first commit in this folder starts its age at zero.

## Assessment tasks

These are repeatable tasks for evaluating a contributor. All of them are graded offline with stubs, mocks and recorded outputs, so no live model calls are needed. Grading assets that don't exist yet are marked *proposed assessment change*.

### Task 1: Debugging (AI evaluation). A model plan crashes the run

- **Files:** `llm.py` (`OpenAIReasoner.plan`), `models.py` (`HappyPathReport.plan`), `agents.py` (`ExplorationAgent.run`).
- **Prompt:** With a model configured, `p2p-qa run --mode happy` crashes with a `ValidationError` on `HappyPathReport.plan`, and no report is written. The recorded model output is `["vendor", "purchase_order"]`. Using the provided stub client (no network), reproduce the crash, fix the root cause so bad advisory output can never abort a run, and add regression tests. Model output must not affect verdicts.
- **Time:** 60–75 minutes.
- **Deliverables:** the fix, regression tests, and a root-cause note of 3–5 sentences.
- **Acceptance criteria:**
  - Each of these recorded outputs makes the run complete with the fallback plan:
    - a list of strings
    - `[{"step": 1}]`
    - `{}`
    - text that isn't JSON
    - an empty string
  - On the strict mock, `happy_path.status` is `PASS`.
  - A valid plan such as `[{"step":"vendor","reason":"r"}]` is kept unchanged.
  - Existing tests still pass, and the new tests make no network calls.

### Task 2: Feature. Record repair proposals as evidence

- **File:** `agents.py` (`AdaptiveRequester.request`).
- **Prompt:** Record every repair proposal, whether rule-based or from the model, in the report. Each record holds:
  - the proposal's source
  - the sanitized payload
  - whether it was accepted
  - the rejection reason: `unchanged`, `null`, `schema_violation` or `unsupported_schema`
  - the fields removed by schema projection
- **Time:** 90–120 minutes.
- **Deliverables:** a model change, the requester change, tests, and a README update.
- **Acceptance criteria:**
  - The proposal `{"new_name":"fixed","injected":"x"}` is retried as `{"new_name":"fixed"}` and recorded as accepted, with `removed_fields=["injected"]`.
  - An identical or null proposal is recorded as rejected and sends no extra request.
  - The two-repair limit still holds (3 steps).
  - A proposed `api_key` value appears as `[REDACTED]`.
  - Reports pass `validate_report_payload`, and the existing `reports/*.json` files still load.

### Task 3: Refactoring. Make the verdict ordering a single policy

- **File:** `judge.py`. `rejection_control`, `invoice_approval_gate`, `overpayment` and `partial_receipt` each hand-code a verdict order, and the orders differ slightly from one another.
- **Prompt:** Pull the shared ordering into one documented helper without changing any behavior. Write characterization tests first.
- **Time:** 75–90 minutes.
- **Grading asset (proposed assessment change):** a golden truth table generated from the current code. It covers status codes (None, 200, 422, 500), before and after state (equal, different, None), and the transition, approval, match and amount-validity flags.
- **Acceptance criteria:**
  - 100% of statuses and assertion lists match the golden table.
  - Each ordering exists in exactly one place.
  - Public method names and aliases are unchanged, and existing tests pass.

### Task 4: Test coverage (agent tool-call evaluation). Cover `OpenAIReasoner`

- **File:** `llm.py`, which currently has no tests.
- **Grading assets (proposed assessment change):** recorded Responses API fixtures:
  - a plan with no tool call
  - a plan with one `function_call`
  - a plan whose tool call uses an out-of-range index
  - valid, non-object and malformed repair outputs
  - an explain output
- **Prompt:** Write offline tests that use a fake `responses.create` to replay the fixtures. If you find a defect, mark the test `xfail(strict=True)` and explain it. Don't change production code.
- **Time:** 60–90 minutes.
- **Acceptance criteria:**
  - Line coverage of `llm.py` is at least 90%.
  - After a tool call, the follow-up request carries a `function_call_output` with the same `call_id` and exactly `operations[index]`. An out-of-range index returns `{"error": "index out of range"}`.
  - Every call uses `store=False` and `max_output_tokens=800`.
  - The tools list contains only the strict `inspect_operation` tool.
  - After 4 calls, `plan`, `repair` and `explain` all fall back, and exactly 4 calls are recorded.
  - `make_reasoner` returns the fallback when an env var is missing or the `openai` import fails.
  - The tests pass with sockets blocked and run in under 5 seconds.

## Grading rubric

Score each criterion 0–4, multiply by its weight, and divide by 4.

| Criterion | Weight | Full credit (4) | Partial (2) | Zero |
| --- | --- | --- | --- | --- |
| Correctness against the spec | 40% | All hidden acceptance tests and golden checks pass; no verdict changes | Main case passes, some recorded variants fail | Main case fails, or verdicts change |
| Regression and edge-case coverage | 30% | New tests fail on the old code and cover every listed edge case; no network calls | Main case only, or tests also pass on the old code | No tests, or tests call live services |
| Code clarity and maintainability | 20% | Fix at the right layer, consistent with the typed-model style, no duplication | Works but patched in the wrong layer (for example, a broad `except` in the runner) | Hard to follow or adds duplication |
| Explanation and verification | 10% | Correct root cause, with commands and before/after output | Correct but unverified | Missing or wrong |

## Submission summary

> I built p2p-qa, a Python 3.11 agent that tests purchase-to-pay APIs. It discovers the OpenAPI contract at runtime, runs happy-path and adversarial financial-control probes, and grades each control as HELD, BREACHED, INCONCLUSIVE, or ERROR with a deterministic, Decimal-based judge. An optional LLM layer proposes plans and schema repairs through one read-only function tool but cannot change verdicts. The code is about 7,000 lines of Python, including tests, with no TypeScript. The repository supports debugging, feature, refactoring, and test-coverage tasks that can be graded offline using mocks, defect-injection fixtures, and recorded model outputs.

**Sharing permission:** Pending owner confirmation.

## Facts not verified

- **Authorship and ownership** of the code; sharing permission is pending owner confirmation.
- **History:** any development before the earlier repository's first commit isn't recorded.
- **Live model path:** never run against a real model. Only stub clients were used.
- **Reference fixture:** never run live. All verification used the bundled mocks.
- **Coverage:** test coverage percentages weren't measured.

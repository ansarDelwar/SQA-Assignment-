# Implementation Checklist

These checkboxes are acceptance gates, not claims that the current code has passed them. Mark an item complete only after review or executable evidence is attached.

## 1. Project foundation

- [x] Require Python 3.11 or newer.
- [x] Use a `src/` package layout and an isolated virtual environment.
- [x] Declare runtime and development dependencies in `pyproject.toml`.
- [x] Keep `.env`, credentials, caches, reports with secrets, and build outputs out of Git.
- [x] Provide deterministic unit tests and HTTP mock fixtures.

## Target fixture compatibility

- [ ] Run `eci-global/agentic-qa-interview` from a separate checkout and virtual environment.
- [ ] Reset `sample_data.db` with the fixture's `seed_database.py` before repeatable mutation runs.
- [ ] Discover `GET /skus`, `GET /invoices/{id}`, and their schemas from the live API.
- [ ] Treat integer IDs, `is_active`, `line_items`, `qty_ordered`, `qty_received`, and `gl_entries` as discovered mappings rather than constants.
- [ ] Never use the fixture source, SQLite database, or documented seed IDs as runtime evidence.
- [ ] Verify GL entries through invoice detail after approval, not only through the approval response.
- [ ] Parse target money responses into `Decimal` and disclose the fixture's upstream float/SQLite precision limitation.
- [ ] Reset or isolate fixture state so one scenario cannot contaminate another verdict.

## 2. Configuration and safety

- [x] Make the base URL configurable and default it to `http://localhost:8000`.
- [x] Restrict execution to loopback unless the operator explicitly allows another origin.
- [x] Validate all request paths as root-relative and same-origin.
- [ ] Set per-request timeout, total action, retry, repair, runtime, and response-size budgets.
- [ ] Refuse mutation unless the target is a mock, disposable environment, or explicitly approved test tenant.
- [ ] Load authentication through a secret-safe provider without persisting values.
- [x] Redact secrets from logs, prompts, exceptions, and reports.

## 3. Discovery and contract mapping

- [x] Attempt `/openapi.json` without assuming it exists.
- [x] Hash and record the discovered contract.
- [x] Resolve supported local `$ref` values and index operations and schemas.
- [x] Treat expected endpoints as matching hints rather than fixed contracts.
- [x] Inspect only safely satisfiable GET operations for seed data.
- [x] Record inspected SKU sources and provenance for usable semantic identifiers.
- [x] Stop unsafe mutation when schemas or required identifiers remain unknown.
- [ ] Support an operator-reviewed mapping profile when OpenAPI is absent.

## 4. HTTP and precision

- [x] Centralize network access in one evidence-recording client.
- [x] Refuse redirects and cross-origin URLs.
- [x] Decode financial values without binary floating-point loss.
- [x] Use `Decimal` for quantities, unit prices, invoice values, exposure, debits, and credits.
- [x] Serialize decimal values according to the discovered contract without precision loss.
- [x] Retry only schema-validation failures with bounded, constrained repair; transport and 5xx failures are not retried.

## 5. Payload synthesis

- [x] Build payloads from discovered properties, required fields, types, enums, defaults, examples, and known context.
- [x] Reuse only observed, schema-provided, or run-created identifiers.
- [x] Keep semantic aliases explicit, narrow, and tested.
- [x] Limit validation-driven repair attempts.
- [x] Reject LLM suggestions containing undiscovered fields; recursively constrain nested repair values.

## 6. Workflow execution

- [ ] Implement the happy path as an explicit state machine.
- [x] Verify each state transition through response content or a follow-up observation.
- [x] Use unique run-scoped PO and invoice identifiers; create vendors only when safe seed vendors are unavailable.
- [x] Isolate each adversarial scenario and capture before/action/after evidence where the public API exposes it.
- [x] Stop dependent steps when a prerequisite is missing.

## 7. Deterministic controls

- [x] Reject invoice value above received value.
- [x] Require a successful three-way match before approval.
- [x] Require explicit partial-receipt disclosure during matching.
- [x] Prevent new POs for inactive vendors.
- [x] Verify invoice-linked journal debits equal credits.
- [x] Reject duplicate invoice numbers within a vendor.
- [x] Prevent cumulative receipts from exceeding ordered quantity.
- [x] Test exact decimal boundaries; multi-line target coverage remains contract-dependent.

## 8. Verdicts and uncertainty

- [x] Define `HELD`, `BREACHED`, `INCONCLUSIVE`, and `ERROR` separately.
- [x] Never infer `HELD` from HTTP status alone.
- [x] Require business-state evidence for both safe and unsafe outcomes.
- [x] Preserve missing evidence and conflicting observations in the report.
- [x] Keep deterministic judgment independent from LLM text.
- [x] Map verdicts to documented, stable CLI exit codes.

## 9. Optional LLM reasoning

- [x] Make LLM configuration optional and provide a deterministic fallback.
- [x] Give the LLM sanitized metadata and read-only inspection only.
- [x] Bound calls by timeout, attempts, tokens, and a four-call run-local budget.
- [ ] Parse model output into a typed proposal rather than an executable command.
- [x] Validate every suggestion against resolved schemas before use.
- [x] Prevent the LLM from dispatching HTTP actions or setting verdicts.
- [ ] Record accepted and rejected proposals without exposing secrets.
- [x] Label generated explanations as advisory.

## 10. Action authorization

- [ ] Route every executable action through one deterministic policy gate.
- [ ] Verify the discovered operation, exact origin, method, schema, workflow preconditions, and remaining budgets before dispatch.
- [ ] Require explicit test-environment authorization before mutation.
- [x] Make the workflow runner, not the planner or LLM, the sole HTTP dispatcher.
- [ ] Preserve rejected proposals as non-executed evidence with a machine-readable reason.

## 11. Reports

- [x] Define and version a Pydantic report model.
- [x] Record timestamps, duration, attempts, sanitized request/response, observations, and assertions.
- [x] Include schema hash, run configuration, evidence gaps, errors, and created-resource IDs.
- [x] Validate the complete report before writing JSON.
- [x] Build HTML only as a renderer of the validated JSON model.
- [x] Test redaction and HTML escaping.

## 12. Stress scenarios

- [x] Require an explicit stress mode/all selection and disposable target confirmation.
- [x] Bound requests and generated data; stress is sequential rather than a load test.
- [ ] Probe concurrent duplicate invoices and repeated state transitions.
- [x] Distinguish functional breaches from availability or timing errors.
- [ ] Record request correlation and idempotency keys where supported.
- [x] Keep stress results separate from ordinary functional verdicts.

## 13. Release evidence

- [x] Run unit tests for calculation, classification, redaction, and serialization.
- [x] Run mocked workflow tests for positive, breach, uncertainty, and error branches.
- [x] Run integration tests against strict and intentionally vulnerable mock profiles.
- [x] Confirm the strict profile produces no demonstrated breaches.
- [x] Confirm each of the seven core defect switches independently produces its intended breach in agent-level tests.
- [x] Review generated JSON/HTML reports for consistency, escaping, responsive layout, and print rendering.
- [x] Document unimplemented and target-dependent limitations.

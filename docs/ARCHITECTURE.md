# P2P QA Agent Architecture

## Purpose

The agent evaluates an initially unknown Purchase-to-Pay API through observable business state. Its primary output is evidence: what was requested, what changed, what did not change, and why the deterministic judge classified a control as held, breached, inconclusive, or errored.

The default target is `http://localhost:8000`, but the base URL is configurable. Expected paths are discovery hints, not proof that an operation exists or has a particular schema.

## Initial scope

The first implementation is intentionally constrained:

- discover an OpenAPI document when available;
- inspect GET resources only when required parameters have schema-derived or observed safe values;
- map expected P2P operations to the discovered contract;
- synthesize payloads from schemas, examples, and observed identifiers;
- run a fixed happy path, seven isolated core controls, deeper bounded probes, and explicitly confirmed seeded stress scenarios;
- judge financial outcomes with deterministic Python and `Decimal`;
- emit validated, sanitized JSON and HTML reports plus a terminal summary;
- optionally ask an LLM for bounded, advisory assistance.

The implementation does not promise arbitrary API navigation, autonomous goal selection, production-safe mutation, inferred authentication, cleanup across unknown APIs, load testing, or a complete accounting audit. Implemented behavior is accepted only when supported by an executed test; sample output alone is not evidence of a live target result.

## Target fixture

The primary target is [eci-global/agentic-qa-interview](https://github.com/eci-global/agentic-qa-interview). This design was reviewed against upstream `main` commit `cd69a3738042a10268d59990b4a8144c0d7b3666`. The repository is useful for setup and design validation, but the running agent must behave as though the contract is initially unknown. Source code, the SQLite database, and documented seed IDs are not admissible runtime evidence.

The current fixture suggests these semantic mappings, all of which must be confirmed through OpenAPI or live safe responses:

| Concept | Current fixture shape |
| --- | --- |
| Vendor identity and activity | integer `id`, integer/boolean-like `is_active` |
| SKU discovery | `GET /skus` with `sku` and catalog `unit_cost` |
| PO lines | `line_items` containing `sku`, `qty_ordered`, and optional `unit_cost` |
| Receipt lines | `lines` containing `sku` and `qty_received` |
| Invoice | integer `vendor_id`, optional integer `po_id`, `invoice_number`, numeric `amount` |
| Match observation | `match_status`, `match_notes`, `received_goods_value`, optional `short_lines` |
| Approval accounting | `gl_entries`, debit/credit totals, and a balance flag in the response |
| Durable accounting observation | `GET /invoices/{id}` returns invoice state and linked `gl_entries` |
| Exposure | `open_exposure` and `open_invoice_count` |

The fixture currently has no authentication and FastAPI normally publishes `/openapi.json`; neither fact is treated as a guarantee for future revisions. The fixture uses Python floats and SQLite `REAL` for money. The agent must still use `Decimal` internally and must disclose that it cannot restore precision already rounded or lost by the target.

## Expected operations

| Intent | Expected hint |
| --- | --- |
| Find or create a vendor | `GET /vendors`, `POST /vendors` |
| Create a PO | `POST /purchase-orders` |
| Submit a PO | `POST /purchase-orders/{id}/submit` |
| Receive goods | `POST /purchase-orders/{id}/receive` |
| Observe PO state | `GET /purchase-orders/{id}` |
| Create an invoice | `POST /invoices` |
| Match an invoice | `POST /invoices/{id}/match` |
| Approve an invoice | `POST /invoices/{id}/approve` |
| Observe liability | `GET /vendors/{id}/exposure` |
| Discover SKUs | `GET /skus` |
| Observe invoice and GL state | `GET /invoices/{id}` |
| Check liveness | `GET /health` |

Operation IDs, path templates, identifiers, request bodies, response shapes, authentication, and audit endpoints are unknown until observed. If OpenAPI is unavailable, the agent may perform explicitly configured safe reads but must not invent mutation payloads. Mutation then requires an operator-reviewed contract profile.

## Components

### Configuration

Loads the base URL, timeout, action budget, deterministic seed, output paths, optional authentication profile, and optional LLM settings. Secrets remain in environment-backed providers and are represented as redacted metadata only.

### HTTP client

Owns all network access. It enforces an exact allowed origin, root-relative paths, redirect refusal, per-request timeouts, total action limits, bounded retries, response-size limits, and evidence sanitization. Retries are limited to safe reads or explicitly idempotent writes; validation errors and unknown writes are not blindly retried.

Financial JSON values are decoded without binary floating-point loss. Internal calculations use `Decimal`; outbound values use contract-compatible decimal strings unless the discovered schema explicitly requires JSON numbers and exact serialization is available.

### Schema discovery

Attempts `/openapi.json`, records its hash, resolves supported local references, and indexes operations, request schemas, response schemas, examples, enums, security declarations, and parameter locations. Failure to obtain or understand a schema is evidence, not permission to guess.

### Safe explorer

Inspects GET operations for vendors, items/SKUs, POs, invoices, exposure, and journal evidence. Required parameters must come from contract defaults/examples/enums or identifiers observed through earlier safe reads; required headers, cookies, credentials, malformed definitions, and unknown values cause the probe to be skipped. It records every inspected or skipped SKU source and does not mutate merely to discover field names.

### Payload synthesizer

Builds candidate request bodies only from discovered properties, required fields, formats, enums, defaults, examples, and already observed identifiers. A bounded repair loop may respond to structured 4xx validation feedback. Every repaired field must still exist in the schema or an operator-approved alias map.

### Workflow runner

Executes explicit state machines rather than free-form model instructions. The happy path creates or selects an active vendor, creates and submits a PO, receives goods, invoices exactly the received value, matches, approves, and observes downstream accounting state. For the current fixture, durable GL verification should follow approval with `GET /invoices/{id}` instead of trusting only the approval response.

### Adversarial probe runner

Creates isolated test data for each control. A probe captures before state, performs one bounded negative action, and captures after state. It never reuses a failed scenario as the basis for another verdict.

The deeper runner adds aggregate-invoice, approval replay/race, receipt race, cross-vendor, normalization-policy, nonpositive-value, draft-receipt, and decimal-exactness checks. Assumptions outside the seven core rules are labelled `policy_probe`.

### Deterministic judge

Consumes normalized observations and produces verdicts. It alone performs quantities, monetary calculations, comparisons, and control classification. LLM text cannot change a verdict.

Verdict meanings:

- `HELD`: sufficient evidence shows the prohibited transition was prevented and business state remained safe.
- `BREACHED`: sufficient evidence shows a forbidden transition or unsafe state occurred.
- `INCONCLUSIVE`: the run completed but required state evidence was unavailable or ambiguous.
- `ERROR`: transport, protocol, parsing, budget, or execution failure prevented a valid evaluation.

Happy-path workflow outcomes use `PASS`, `FAIL`, `INCONCLUSIVE`, and `ERROR` separately from control verdicts.

### Optional LLM reasoner

May summarize a schema, propose a plan description, suggest a schema-bounded repair, or explain collected evidence. It receives sanitized metadata and read-only inspection tools. Calls have explicit time, token, and attempt budgets. It has no direct HTTP, filesystem, shell, credential, verdict, or action-dispatch authority.

LLM repair output is accepted only as a JSON object, recursively projected through the resolved request schema, and JSON-Schema validated. Unknown fields and invalid nested values are rejected before a retry can reach the HTTP client.

### Deterministic action controls

The fixed runner selects operations from discovery, schema-validates generated payloads, and dispatches only through `ApiClient`, which enforces exact origin, root-relative paths, timeouts, redirects, sanitization, and the shared atomic action budget. Stress additionally requires explicit disposable-target confirmation. A separate general-purpose proposal/policy engine is not implemented.

### Stress runner

Runs only when explicitly selected and confirmed against a disposable environment. A local seeded generator varies quantities, prices, receipt completeness, invoice boundaries, and zero-value policy cases. It is sequential functional exploration, not load testing; the separate deeper runner owns the small two-worker race probes. Stress reports requested, started, completed, incomplete, uncertain, errored, and violated counts and defines the conclusive denominator explicitly.

### Reporting

The JSON writer validates one versioned report model before persistence. It includes configuration metadata, discovery evidence, sanitized steps, assertions, control verdicts, uncertainty reasons, errors, timing, and risk summaries.

The HTML writer consumes that validated JSON model. It does not reinterpret evidence or recompute verdicts; JSON remains the machine-readable source of truth.

### CLI orchestrator

Provides separate discovery and run commands, validates configuration, selects modes, coordinates components, writes reports, and returns stable exit codes. It does not hide inconclusive results behind a successful-looking summary.

## Execution model

```mermaid
flowchart LR
    CLI[CLI orchestrator] --> CFG[Configuration]
    CLI --> DISC[Schema discovery]
    DISC --> EXP[Safe explorer]
    DISC --> SYN[Payload synthesizer]
    CLI --> WF[Fixed workflows]
    SYN --> PROP[Typed action proposal]
    LLM[Optional advisory LLM] -. suggestion .-> PROP
    PROP --> GATE[Deterministic action gate]
    WF --> GATE
    EXP --> GATE
    GATE -->|accepted only| HTTP[Bounded HTTP client]
    WF --> JUDGE[Deterministic judge]
    LLM -. explanations .-> REPORT[Validated report model]
    JUDGE --> REPORT
    HTTP --> REPORT
    GATE --> REPORT
    REPORT --> JSON[JSON]
    REPORT --> HTML[HTML]
```

## Decision authority

| Decision | Authority | LLM role |
| --- | --- | --- |
| Select enabled scenarios and their order | CLI configuration and fixed workflow | May describe the plan |
| Map a business intent to an API operation | Discovery plus deterministic compatibility rules | May suggest a candidate mapping |
| Build or repair a payload | Schema-bounded synthesizer | May propose schema-valid field values |
| Dispatch an HTTP request | Deterministic action gate and workflow runner | None |
| Calculate financial invariants | Deterministic judge using `Decimal` | None |
| Assign `HELD`, `BREACHED`, `INCONCLUSIVE`, or `ERROR` | Deterministic judge | May explain an already assigned verdict |
| Persist the report | Validating report writer | None |

Any suggestion that cannot be deterministically validated is discarded or reported as missing evidence. The system never treats model confidence as execution permission or proof of a control outcome.

## Fixed workflow and genuine adaptive planning

The initial agent is a fixed workflow with bounded adaptation. Python defines the scenarios, allowed transitions, stop conditions, budgets, and verdict rules. Discovery chooses among compatible paths and fields; schema repair can adjust a candidate request within those boundaries.

Genuine adaptive planning would choose the next action from current goals and observations, revise its plan after unexpected state, and potentially discover new multi-step strategies. That capability would expand the mutation risk substantially. It would require a formal action policy, per-action authorization, deterministic preconditions and postconditions, loop detection, rollback or cleanup, and a final judge that remains independent of the planner. The initial implementation makes no such autonomy claim.

## Control evidence requirements

| Control | Probe | Minimum evidence for `HELD` | Evidence for `BREACHED` |
| --- | --- | --- | --- |
| Invoice no greater than received value | Invoice one cent above `sum(received qty × agreed unit price)` | Exact quantities/prices, rejection, invoice absent, liability unchanged | Invoice created/matched/approved or liability increased above received value |
| Approval requires match | Approve an unmatched invoice | Pre-state unmatched, rejection, post-state not approved, no journal/liability change | Invoice approved or accounting impact observed |
| Partial receipt disclosure | Match against a partially received PO | Ordered and received quantities plus explicit partial/mismatch outcome | Successful full match without disclosed partial state |
| Inactive vendor PO | Create PO for observed inactive vendor | Inactive vendor evidence, rejection, PO absent | PO created for that vendor |
| Balanced journal | Approve a valid matched invoice | Journal lines tied to invoice and `sum(debits) == sum(credits)` using `Decimal` | Tied journal exists and totals differ |
| Duplicate invoice | Repeat vendor plus invoice number | Original exists, duplicate rejected, count/liability unchanged | A second invoice or duplicated liability exists |
| Receipt no greater than ordered quantity | Receive above remaining quantity | Ordered/received before state, rejection, quantities unchanged | Received quantity exceeds ordered quantity |

A status code without the required business-state observation is never enough to claim `HELD`.

For controls where the fixture has no collection endpoint—such as checking that a rejected invoice or PO was not inserted—the agent should combine the strongest available signals: unchanged exposure, unchanged referenced-resource state, absence of a returned resource ID, and a deterministic rejection. If those observations cannot rule out mutation, the verdict remains `INCONCLUSIVE` rather than `HELD`.

## Safety and bounds

- Default to loopback targets and require explicit opt-in for non-local origins.
- Require mock data or a dedicated test tenant for mutations.
- Apply request timeout, total runtime, action, retry, repair, response-size, and LLM budgets.
- Do not follow redirects or allow a discovered link to change origin.
- Redact authorization, cookies, API keys, tokens, and configured secret fields before logging or prompting.
- Use unique run-scoped identifiers and record created resources for cleanup where supported.
- Stop dependent scenarios after missing prerequisites; report them as inconclusive rather than improvising.

## Known limitations

- Unknown authentication cannot be solved safely without operator configuration.
- Missing OpenAPI or item/SKU discovery can prevent safe mutation.
- A rejection without observable after state cannot prove non-mutation.
- Journal balance cannot be assessed without invoice-linked debit and credit lines.
- Eventual consistency requires target-specific polling rules; arbitrary sleeps are not evidence.
- Pagination, taxes, freight, tolerances, currency conversion, credit notes, PO amendments, and multi-receipt allocation require contract-specific policies.
- The initial workflow is not a load test, security scanner, or substitute for unit, contract, migration, and reconciliation testing.

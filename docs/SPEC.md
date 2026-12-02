# Emergency Assistance Funding MCP Server — Specification (`docs/SPEC.md`)

**Status:** Initial Baseline (Pre-Implementation)

**Stack:** Python 3.11+, `uv`, SQLite (`sqlite3`), official Python MCP SDK (`mcp==2.3.0`) over local `stdio` transport

---

## 1. Requirements

### Users & Workflows

Three authenticated staff roles operate within a nonprofit tenant:

* **Case Worker:** Looks up participants and funds; submits new assistance requests; views requests and funding summaries.
* **Program Manager:** Reviews pending requests; approves (reserving funds) or rejects them; views records and summaries.
* **Finance Staff:** Records simulated full payments against approved requests; views records and summaries.



### Goals & Non-Goals

* **Goals:** Replace spreadsheet tracking with a headless, locally persisted MCP server enforcing exact USD cent arithmetic, atomic funding reservations, role-based access control, and strict nonprofit isolation.


* **Non-Goals (Out of Scope):** UI/frontend, real payment/banking APIs, live OAuth/IdP infrastructure, remote hosting, custom LLM agents, MCP resources/prompts, participant intake, grant creation, request editing, partial payments, cancellations, refunds, external payment failures, and creation idempotency keys.



### Functional & Non-Functional Requirement IDs

| ID | Requirement |
| --- | --- |
| **REQ-01** | **Lookup & Summaries:** All roles can list participants, list funds, list/get requests, and retrieve per-fund and org-wide funding summaries (`allocated`, `committed`, `paid`, `available`) scoped to their nonprofit. |
| **REQ-02** | **Request Creation:** Only `case_worker` can create a `Pending` request for an existing participant and fund in their nonprofit; submission does not reserve funds. |
| **REQ-03** | **Request Immutability:** Requests cannot be edited after creation; no update or delete tools exist. |
| **REQ-04** | **Approval & Reservation:** Only `program_manager` can approve a `Pending` request; approval atomically transitions `Pending -> Approved` and adds full `amount_cents` to `funds.committed_cents` iff `available_cents >= amount_cents`. |
| **REQ-05** | **Rejection:** Only `program_manager` can reject a `Pending` request (`Pending -> Rejected`); fund balances remain unchanged. |
| **REQ-06** | **Simulated Payment:** Only `finance_staff` can record payment on an `Approved` request (`Approved -> Paid`), atomically moving `amount_cents` from `committed_cents` to `paid_cents` without changing `available_cents`. Succeeds at most once. |
| **REQ-07** | **Exact USD Arithmetic:** Inputs accept positive USD strings (`amount_usd`, up to 2 decimals), strictly parsed via `Decimal` into integer cents (`amount_cents > 0`); floats are never used. Responses return both `amount_cents` and `amount_usd`. |
| **REQ-08** | **Concurrency Safety:** Competing approvals against the same fund are serialized via SQLite `BEGIN IMMEDIATE` transactions, guarded conditional `UPDATE`, and a table-level `CHECK` constraint so funds can never be overspent. |
| **REQ-09** | **State Transition & Retry Safety:** Invalid transitions (including repeated approvals, rejections, or payment retries) return `INVALID_STATE_TRANSITION` and leave business state and balances unchanged. |
| **REQ-10** | **Server-Resolved Identity:** Caller identity is read solely from environment variable `BONTERRA_STAFF_ID` and resolved against `staff_users` on every call; missing or unknown identities fail with `UNAUTHENTICATED`. Tool arguments and stored text cannot grant permissions. |
| **REQ-11** | **Tenant Isolation:** Every read and write is scoped to `caller.nonprofit_id`. Cross-nonprofit IDs return `NOT_FOUND` (never leaking existence). Invalid or unauthorized calls mutate zero state. |
| **REQ-12** | **Local Persistence & Lifecycle:** State persists in SQLite (`BONTERRA_DB_PATH`, default `./data/assistance.db`). A dedicated reset/seed CLI initializes and seeds 2 nonprofits. Normal `serve` startup never auto-seeds or creates an empty DB; if uninitialized, it logs an error to `stderr` and exits non-zero. |
| **REQ-13** | **MCP Compliance & Stdio Hygiene:** Expose 9 discoverable tools via `mcp==2.3.0` with validated schemas, `ToolAnnotations`, and structured JSON outputs/errors. All server logs go exclusively to `stderr`.

 |

---

## 2. Business Behavior

### State Machine & Transitions

* Initial state on creation: `Pending`.
* Permitted transitions: `Pending -> Approved`, `Pending -> Rejected`, `Approved -> Paid`.
* Terminal states: `Rejected`, `Paid`. All other transitions (including `Pending -> Paid`, `Approved -> Approved`, `Approved -> Rejected`, `Paid -> Paid`) fail with `INVALID_STATE_TRANSITION` and perform zero mutations.



### Budget Calculations

For every fund:


$$\text{available\_cents} = \text{allocated\_cents} - \text{committed\_cents} - \text{paid\_cents}$$


`available_cents` is always derived, never stored.

* **Create (`Pending`):** `committed` $+0$, `paid` $+0$, `available` $+0$.
* **Approve (`Pending -> Approved`):** Requires `available_cents >= amount_cents`; sets `committed += amount_cents` (`available -= amount_cents`).
* **Reject (`Pending -> Rejected`):** `committed` $+0$, `paid` $+0$, `available` $+0$.
* **Pay (`Approved -> Paid`):** Sets `committed -= amount_cents`, `paid += amount_cents` (`available` unchanged).



### Validation, Concurrency & Retries

* **Validation:** `amount_usd` must be a trimmed string matching `^\d+(\.\d{1,2})?$` (no signs, currency symbols, commas, or scientific notation) representing a value strictly `> 0.00` (and `<= 10000000.00`). `purpose` is trimmed and required (1–500 chars). Optional `decision_note` (1–500 chars when provided) and `payment_reference` (1–100 chars when provided) are rejected if blank; omitted `payment_reference` auto-generates `SIM-PAY-<12-hex-chars>`.
* **Concurrency:** Write operations (`approve_assistance_request`, `record_payment`) open explicit `BEGIN IMMEDIATE` transactions on SQLite connections configured with `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=5000`, and `PRAGMA foreign_keys=ON`. Acquisition of the write lock before reading balances serializes concurrent approvals across connections/threads; the fund update further guards `allocated_cents - committed_cents - paid_cents >= :amount_cents`, rolling back with `INSUFFICIENT_FUNDS` if zero rows match.
* **Retries:** Approve, reject, and payment retries on already-transitioned requests deterministically return `INVALID_STATE_TRANSITION` with zero balance effects. Request creation is non-idempotent in v1 (creation idempotency keys are deferred as a documented limitation).

---

## 3. Data Model

### Entities, Relationships & Ownership

All domain tables carry `nonprofit_id` referencing `nonprofits(id)` to enforce tenant ownership at the schema and query layers:

| Table | Columns | Constraints & Indexes |
| --- | --- | --- |
| **nonprofits** | `id TEXT PK`, `name TEXT NOT NULL` | — |
| **staff_users** | `id TEXT PK`, `nonprofit_id TEXT NOT NULL FK`, `name TEXT NOT NULL`, `role TEXT NOT NULL` | `CHECK (role IN ('case_worker','program_manager','finance_staff'))` |
| **participants** | `id TEXT PK`, `nonprofit_id TEXT NOT NULL FK`, `name TEXT NOT NULL` | Index `(nonprofit_id, name)` |
| **funds** | `id TEXT PK`, `nonprofit_id TEXT NOT NULL FK`, `name TEXT NOT NULL`, `allocated_cents INTEGER NOT NULL`, `committed_cents INTEGER NOT NULL`, `paid_cents INTEGER NOT NULL` | `CHECK (allocated_cents >= 0 AND committed_cents >= 0 AND paid_cents >= 0 AND committed_cents + paid_cents <= allocated_cents)` |
| **assistance_requests** | `id TEXT PK`, `nonprofit_id TEXT NOT NULL FK`, `participant_id TEXT NOT NULL FK`, `fund_id TEXT NOT NULL FK`, `purpose TEXT NOT NULL`, `amount_cents INTEGER NOT NULL`, `status TEXT NOT NULL`, `created_by TEXT NOT NULL FK`, `created_at TEXT NOT NULL`, `decided_by TEXT FK`, `decided_at TEXT`, `decision_note TEXT`, `paid_by TEXT FK`, `paid_at TEXT`, `payment_reference TEXT` | `CHECK (amount_cents > 0)`, `CHECK (status IN ('Pending','Approved','Rejected','Paid'))`, Index `(nonprofit_id, status, created_at)` |

### Exact Monetary Arithmetic

All database columns and internal calculations use Python `int` / SQLite `INTEGER` cents. `amount_usd` strings are parsed exclusively via `decimal.Decimal` (`(value * 100).to_integral_exact()`), and formatted back as `f"{cents // 100}.{cents % 100:02d}"` (`amount_usd`) alongside `amount_cents`.

### Synthetic Seed Data & Initialization Separation

The standalone reset command (`uv run bonterra-reset`) drops/recreates the schema and seeds deterministic fixtures:

* **Nonprofit 1 (`np-bridge`, "Community Bridge"):**
* Staff: `staff-cb-cw-1` (`case_worker`), `staff-cb-pm-1` (`program_manager`), `staff-cb-pm-2` (`program_manager` — supports two-manager concurrent approval testing), `staff-cb-fin-1` (`finance_staff`).
* Participants: `part-cb-1` (Jordan Rivera), `part-cb-2` (Aisha Brooks).
* Funds: `fund-cb-housing` ("Housing & Rent Relief", `$10,000.00`), `fund-cb-utilities` ("Utility & Transit Aid", `$1,000.00`).


* **Nonprofit 2 (`np-harbor`, "Harbor Hope Network"):**
* Staff: `staff-hh-cw-1` (`case_worker`), `staff-hh-pm-1` (`program_manager`), `staff-hh-fin-1` (`finance_staff`).
* Participants: `part-hh-1` (Carlos Mendez).
* Funds: `fund-hh-emergency` ("Harbor Emergency Fund", `$5,000.00`).


* **Startup Guard:** Normal startup (`uv run bonterra-serve`) checks that the SQLite file exists and contains all five required tables (plus seeded `nonprofits`). If missing or uninitialized, it writes an actionable message to `stderr` and exits with code `1` without creating a database file.

---

## 4. MCP Interface

Built with `mcp==2.3.0` (`MCPServer` over `stdio`), returning structured JSON outputs via Pydantic models. Full JSON Schemas appear in the **Appendix**.

| Tool | Allowed Roles | Annotations (`RO / Dest / Idemp / OpenW`) | Side Effects & Ordering |
| --- | --- | --- | --- |
| `list_participants` | All | `true / - / - / false` | Read-only; optional case-insensitive `search` on name; ordered by `id ASC`. |
| `list_funds` | All | `true / - / - / false` | Read-only; returns tenant funds with derived `available`; ordered by `id ASC`. |
| `get_funding_summary` | All | `true / - / - / false` | Read-only; optional `fund_id` filter plus org-wide totals. |
| `create_assistance_request` | `case_worker` | `false / false / false / false` | Inserts `Pending` request; validates tenant ownership of `participant_id` and `fund_id`; no balance change. |
| `list_assistance_requests` | All | `true / - / - / false` | Read-only; optional `status`, `fund_id`, `participant_id` filters; ordered `created_at DESC, id ASC`. |
| `get_assistance_request` | All | `true / - / - / false` | Read-only; returns one tenant-scoped request by `request_id`. |
| `approve_assistance_request` | `program_manager` | `false / false / false / false` | Atomic `Pending -> Approved` + reserves `amount_cents` into `committed_cents`. |
| `reject_assistance_request` | `program_manager` | `false / false / false / false` | Atomic `Pending -> Rejected`; optional `decision_note`; no balance change. |
| `record_payment` | `finance_staff` | `false / false / false / false` | Atomic `Approved -> Paid`; shifts `amount_cents` from `committed_cents` to `paid_cents`. |

*(Per MCP `ToolAnnotations` semantics, `destructiveHint` and `idempotentHint` apply only to non-read-only tools.)*

### Structured Error Behavior

Domain and auth failures return an MCP tool result with `isError=True` and a JSON error payload `{ "error": { "code", "message", "details" } }`:

* `UNAUTHENTICATED`: Missing or unrecognized `BONTERRA_STAFF_ID`.
* `FORBIDDEN`: Valid staff user lacks required role for the action.
* `NOT_FOUND`: Entity (`participant_id`, `fund_id`, `request_id`) does not exist in the caller's nonprofit.
* `VALIDATION_ERROR`: Malformed or out-of-range input (e.g., `amount_usd <= 0`, `3` decimal places, blank `purpose`).
* `INSUFFICIENT_FUNDS`: Approval amount exceeds fund `available_cents`.
* `INVALID_STATE_TRANSITION`: Action disallowed for the request's current status.

---

## 5. Permissions & Identity Enforcement

* **Identity Resolution:** On every tool invocation, the server reads `BONTERRA_STAFF_ID` from the process environment (injected by the MCP client launcher) and queries `staff_users` to resolve `(id, nonprofit_id, role)`. Missing or unknown IDs immediately fail with `UNAUTHENTICATED`.


* **No Privilege Escalation:** No tool accepts `staff_id`, `role`, or `nonprofit_id` parameters; prompt instructions or text in `purpose`/`decision_note` are treated strictly as untrusted data.


* **Service-Layer Enforcement:** Role checks and `nonprofit_id` predicates live inside the core service layer rather than only in MCP wrappers, guaranteeing identical enforcement across MCP calls and direct tests.
* **Cross-Tenant Masking:** Queries filter by `WHERE id = ? AND nonprofit_id = ?`. Accessing another nonprofit's valid ID returns `NOT_FOUND` (not `FORBIDDEN`) to prevent tenant ID enumeration.

---

## 6. Acceptance Criteria

| ID | Scenario | Expected Outcome |
| --- | --- | --- |
| **AC-01** | **Happy Path (Brief Example):** `staff-cb-cw-1` creates `$300.00` request (`fund-cb-housing`, `$10,000.00`); `staff-cb-pm-1` approves; `staff-cb-fin-1` records payment; retrieve summary. | After create: `Pending`, `$10,000.00` available. After approve: `Approved`, `$300.00` committed, `$0.00` paid, `$9,700.00` available. After pay: `Paid`, `$0.00` committed, `$300.00` paid, `$9,700.00` available.

 |
| **AC-02** | **Rejection Flow:** `staff-cb-pm-1` rejects a `Pending` `$400.00` request. | Status becomes `Rejected`; fund balances remain unchanged; subsequent approve/pay fails with `INVALID_STATE_TRANSITION`. |
| **AC-03** | **Insufficient Funds:** `staff-cb-pm-1` attempts to approve a `$1,000.01` request against `fund-cb-utilities` (`$1,000.00`). | Fails with `INSUFFICIENT_FUNDS`; request remains `Pending`; fund remains `$0.00` committed, `$1,000.00` available. |
| **AC-04** | **Competing Approvals:** Two `$600.00` `Pending` requests on `fund-cb-utilities` (`$1,000.00`). `staff-cb-pm-1` and `staff-cb-pm-2` approve simultaneously via two DB connections synchronized on a threading barrier. | Exactly one succeeds (`Approved`, `$600.00` committed, `$400.00` available); the other fails with `INSUFFICIENT_FUNDS` and stays `Pending`. |
| **AC-05** | **Repeated Approval & Payment Retry:** Approve an already `Approved` request; pay an already `Paid` request. | Both return `INVALID_STATE_TRANSITION`; `committed_cents` and `paid_cents` are unchanged. |
| **AC-06** | **Role Restrictions:** `case_worker` calls approve/pay; `program_manager` calls create/pay; `finance_staff` calls create/approve/reject. | All return `FORBIDDEN`; zero state changes. |
| **AC-07** | **Cross-Nonprofit Isolation:** `staff-hh-cw-1` (`np-harbor`) lists/gets `np-bridge` requests or tries creating a request using `part-cb-1` or `fund-cb-housing`. | Lists return only `np-harbor` rows; targeted get/create/approve/pay calls return `NOT_FOUND`; zero state changes. |
| **AC-08** | **Identity & Input Validation:** Unset/unknown `BONTERRA_STAFF_ID`; invalid `amount_usd` (`"0"`, `"-10"`, `"10.999"`, `"10e2"`, `"$50"`); blank `purpose`. | Missing/unknown identity returns `UNAUTHENTICATED`; invalid inputs return `VALIDATION_ERROR`; zero state changes. |
| **AC-09** | **Startup Guard:** Run `bonterra-serve` against a non-existent or unseeded DB path. | Exits non-zero with clear error on `stderr`; does not create or seed the DB file. |
| **AC-10** | **MCP E2E & Demo:** Automated test and runnable demo script connect over `stdio`, discover tools, execute full `create -> approve -> pay -> summary` lifecycle using respective fixture identities. | All 9 tools discovered with schemas and `ToolAnnotations`; structured outputs match AC-01 balances. |

---

## 7. Implementation Methodology

### Ordered Tasks & Verification Gates

1. **Project Scaffold & DB Layer (`T1`):** Initialize `uv` project, pin `mcp==2.3.0` and `pytest`, implement SQLite connection helpers (`WAL`, `busy_timeout`, `foreign_keys`), schema DDL with `CHECK` constraints, `bonterra-reset` CLI, and DB readiness check.
*Gate:* `bonterra-reset` creates deterministic seed data; startup check fails cleanly on uninitialized DB.
2. **Money & Domain Models (`T2`, depends on `T1`):** Implement strict `Decimal` USD parser/formatter, error hierarchy, and Pydantic I/O schemas matching the Appendix.
*Gate:* Unit tests pass for cent math edge cases (`"0.01"`, `"300"`, `"300.00"`, invalid strings).
3. **Service Layer & Authorization (`T3`, depends on `T1, T2`):** Implement identity resolver, role guard, tenant-scoped queries, `BEGIN IMMEDIATE` approval/payment transactions, and all 9 service operations.
*Gate:* Unit and multi-threaded barrier concurrency tests pass AC-01 through AC-09.
4. **MCP Server Wiring (`T4`, depends on `T3`):** Register all 9 tools on `MCPServer` with `ToolAnnotations`, structured error wrapping (`isError=True`), `stderr`-only logging, and `bonterra-serve` CLI.
*Gate:* `stdout` contains only MCP JSON-RPC frames; tool discovery returns expected schemas/annotations.
5. **E2E Test, Demo Script & Traceability (`T5`, depends on `T4`):** Implement automated MCP `stdio` E2E test, reproducible multi-identity client demo script, requirement-to-code-to-test mapping, and submission docs.
*Gate:* Full `pytest` suite and demo script run green from a freshly reset DB.

### AI Coding Agent Delegation & Review Strategy

* **Scoping:** Delegate one task (`T1`–`T5`) at a time with explicit `REQ-*` IDs, exact file paths, and schemas from this spec—never open-ended "build the whole app" prompts.
* **Review Gates:** Before accepting any AI-generated diff, manually verify: (a) no float arithmetic in money paths, (b) `BEGIN IMMEDIATE` + guarded `UPDATE` + rollback handling on approval/payment, (c) `nonprofit_id` filter on every SQL query, (d) no `print()`/logging to `stdout`, and (e) independent execution of `pytest` and the live `stdio` client demo.

---

## 8. Production Security (HTTP-Hosted MCP)

In production over Streamable HTTP, the MCP server operates as an **OAuth 2.1 Resource Server (RS)** paired with an external Authorization Server (AS) such as Okta or Entra ID, publishing **RFC 9728 Protected Resource Metadata** (`/.well-known/oauth-protected-resource`) so clients discover the AS and required scopes:

1. **Token Validation:** Every HTTP request requires `Authorization: Bearer <jwt>`. Server middleware (e.g., `mcp.server.auth`) validates the JWT signature against cached JWKS keys, enforces `iss`, `exp`/`nbf`, exact `aud` matching the MCP server's Resource Indicator (RFC 8707), and rejects missing/expired/audience-mismatched tokens with HTTP `401` + `WWW-Authenticate`.
2. **Tenant & Role Mapping:** Rather than trusting arbitrary prompt input or self-asserted headers, the server maps the verified `sub` (and signed `org_id`/group claims or a server-side directory/DB lookup keyed by `(iss, sub)`) to the caller's `nonprofit_id` and business role (`case_worker`, `program_manager`, `finance_staff`). OAuth scopes gate coarse API access (e.g., `assistance:read`, `assistance:write`), while the service layer continues enforcing fine-grained role and tenant authorization on every operation.
3. **Hardening:** Enforce TLS, short-lived tokens, strict CORS/Origin checks against DNS rebinding, audit logging of `(sub, nonprofit_id, tool, request_id)` without sensitive PII, and rate limiting.

---

## 9. Open Questions & Assumptions

| Open Question for Business | Documented Assumption (Used for v1) |
| --- | --- |
| Should a Program Manager be allowed to approve a request they submitted if a user holds multiple roles? | Each staff user has exactly one role in v1, preventing self-approval structurally. |
| Should `payment_reference` be required from Finance Staff (e.g., check/ACH ID) or system-generated? | Optional on input; if omitted, server generates `SIM-PAY-<12-hex>`. |
| Should rejection require a mandatory reason note for auditability? | `decision_note` is optional on both approve and reject so minimal clients work smoothly while still supporting audit notes. |
| Should there be a per-request maximum dollar cap or approval threshold? | Bounded only by available fund balance (and sanity input ceiling `$10,000,000.00`). |
| Should duplicate submissions of the same request (e.g., network retry during creation) be deduplicated? | Deferred; creation does not enforce idempotency keys in v1 (tracked as next priority). |

---

## 10. Revisions

| Date | Change Summary | Reason |
| :--- | :--- | :--- |
| 2026-12-03 | Moved `PRAGMA journal_mode = WAL` from `db.connect()` into `db.reset_database()`. | WAL mode persists in the SQLite database header once enabled; removing it from `connect()` ensures read-only operations and `verify_database_ready()` never issue a journal-mode write. |
| 2026-12-03 | Added `bonterra-demo` CLI entry point (`emergency_assistance.demo:main`) in `pyproject.toml`. | Provides a single-command, reproducible MCP `stdio` client demonstration across all three fixture roles without requiring an LLM. |

---

## 11. Requirement-to-Implementation-to-Test Traceability

*Verified on 2026-12-03: `uv run pytest -v` (`40 passed in 19.57s`), `uv run bonterra-demo` (end-to-end pass), `uv run ruff check .` (0 errors), `uv run basedpyright` (0 errors). No checks were skipped or left unrun.*

| Req ID | Implementation | Automated Tests | Result |
| :--- | :--- | :--- | :--- |
| **REQ-01** | `service.py`: `list_participants`, `list_funds`, `get_funding_summary`, `list_assistance_requests`, `get_assistance_request`; `server.py` tools | `test_service.py::test_ac01_happy_path_and_funding_calculations`, `test_ac06_*`, `test_mcp_e2e.py::test_ac10_*` | Pass |
| **REQ-02** | `service.py`: `create_assistance_request`; `server.py`: `create_assistance_request` | `test_service.py::test_ac01_happy_path_and_funding_calculations`, `test_ac06_*`, `test_mcp_e2e.py::test_ac10_*` | Pass |
| **REQ-03** | No update/delete service methods or MCP tools registered (`server.py` exposes 9 tools only) | `test_mcp_e2e.py::test_ac10_mcp_stdio_discovery_lifecycle_and_annotations` (exact 9-tool set) | Pass |
| **REQ-04** | `service.py`: `approve_assistance_request` (`BEGIN IMMEDIATE` + guarded fund `UPDATE`) | `test_service.py::test_ac01_*`, `test_ac03_*`, `test_funds_check_constraint_*`; `test_mcp_e2e.py::test_ac10_*` | Pass |
| **REQ-05** | `service.py`: `reject_assistance_request`; `server.py`: `reject_assistance_request` | `test_service.py::test_ac02_rejection_leaves_funding_unchanged_and_is_terminal` | Pass |
| **REQ-06** | `service.py`: `record_payment` (`committed -= amount`, `paid += amount`) | `test_service.py::test_ac01_*`, `test_ac05_*`; `test_concurrency.py::test_competing_approval_and_payment_on_same_request_succeed_once`; `test_mcp_e2e.py::test_ac10_*` | Pass |
| **REQ-07** | `models.py`: `parse_usd_to_cents`, `format_cents_to_usd`, `BalanceSummary`, `FundSummary` | `test_service.py::test_exact_usd_parsing_and_formatting` (7 cases), `test_invalid_usd_strings_rejected` (16 cases) | Pass |
| **REQ-08** | `db.py`: `WAL`, `busy_timeout=5000`, `immediate_transaction`, `funds` `CHECK` constraint; `service.py`: guarded `UPDATE` | `test_concurrency.py::test_ac04_competing_approvals_by_two_managers_cannot_overspend`, `test_five_way_competing_approvals_strictly_respect_fund_cap`, `test_competing_approval_and_payment_on_same_request_succeed_once`; `test_service.py::test_funds_check_constraint_*` | Pass |
| **REQ-09** | `service.py`: explicit status checks + `WHERE status = ...` guards raising `InvalidStateTransitionError` | `test_service.py::test_ac02_*`, `test_ac05_*`; `test_mcp_e2e.py::test_ac10_*` | Pass |
| **REQ-10** | `service.py`: `_resolve_caller` (`BONTERRA_STAFF_ID` -> `staff_users`), `_require_roles`; no identity args on tools | `test_service.py::test_ac08_missing_or_unknown_identity_rejected`, `test_ac08_prompt_injection_text_in_purpose_grants_no_permissions`; `test_mcp_e2e.py::test_mcp_stdio_auth_validation_and_cross_tenant_errors` | Pass |
| **REQ-11** | `service.py`: `WHERE nonprofit_id = ?` on all queries, cross-tenant `NotFoundError` masking | `test_service.py::test_ac07_cross_nonprofit_isolation_masks_foreign_records`; `test_mcp_e2e.py::test_mcp_stdio_auth_validation_and_cross_tenant_errors` | Pass |
| **REQ-12** | `db.py`: `reset_database`, `verify_database_ready`; `cli.py`: `reset_main`, `serve_main` | `test_service.py::test_ac09_verify_database_ready_rejects_uninitialized_db_without_creating_file`; `test_mcp_e2e.py::test_ac09_cli_serve_exits_nonzero_on_uninitialized_db` | Pass |
| **REQ-13** | `server.py`: `MCPServer` (`mcp==2.3.0`), `ToolAnnotations`, `structured_output=True`, `_execute` -> `ToolError(JSON)`; `cli.py`: `stderr`-only logging | `test_mcp_e2e.py::test_ac10_mcp_stdio_discovery_lifecycle_and_annotations`, `test_mcp_stdio_auth_validation_and_cross_tenant_errors`, `test_ac09_cli_serve_exits_nonzero_on_uninitialized_db` | Pass |

---

## Appendix: MCP Tool Input & Output JSON Schemas

### Shared Definitions (`$defs`)

```json
{
  "$defs": {
    "ErrorPayload": {
      "type": "object",
      "required": ["error"],
      "additionalProperties": false,
      "properties": {
        "error": {
          "type": "object",
          "required": ["code", "message"],
          "additionalProperties": false,
          "properties": {
            "code": {
              "type": "string",
              "enum": [
                "UNAUTHENTICATED",
                "FORBIDDEN",
                "NOT_FOUND",
                "VALIDATION_ERROR",
                "INSUFFICIENT_FUNDS",
                "INVALID_STATE_TRANSITION"
              ]
            },
            "message": { "type": "string" },
            "details": { "type": ["object", "null"] }
          }
        }
      }
    },
    "Participant": {
      "type": "object",
      "required": ["id", "nonprofit_id", "name"],
      "additionalProperties": false,
      "properties": {
        "id": { "type": "string" },
        "nonprofit_id": { "type": "string" },
        "name": { "type": "string" }
      }
    },
    "BalanceSummary": {
      "type": "object",
      "required": [
        "allocated_cents", "allocated_usd",
        "committed_cents", "committed_usd",
        "paid_cents", "paid_usd",
        "available_cents", "available_usd"
      ],
      "additionalProperties": false,
      "properties": {
        "allocated_cents": { "type": "integer", "minimum": 0 },
        "allocated_usd": { "type": "string" },
        "committed_cents": { "type": "integer", "minimum": 0 },
        "committed_usd": { "type": "string" },
        "paid_cents": { "type": "integer", "minimum": 0 },
        "paid_usd": { "type": "string" },
        "available_cents": { "type": "integer", "minimum": 0 },
        "available_usd": { "type": "string" }
      }
    },
    "FundSummary": {
      "type": "object",
      "required": [
        "id", "nonprofit_id", "name",
        "allocated_cents", "allocated_usd",
        "committed_cents", "committed_usd",
        "paid_cents", "paid_usd",
        "available_cents", "available_usd"
      ],
      "additionalProperties": false,
      "properties": {
        "id": { "type": "string" },
        "nonprofit_id": { "type": "string" },
        "name": { "type": "string" },
        "allocated_cents": { "type": "integer", "minimum": 0 },
        "allocated_usd": { "type": "string" },
        "committed_cents": { "type": "integer", "minimum": 0 },
        "committed_usd": { "type": "string" },
        "paid_cents": { "type": "integer", "minimum": 0 },
        "paid_usd": { "type": "string" },
        "available_cents": { "type": "integer", "minimum": 0 },
        "available_usd": { "type": "string" }
      }
    },
    "AssistanceRequest": {
      "type": "object",
      "required": [
        "id", "nonprofit_id", "participant_id", "fund_id",
        "purpose", "amount_cents", "amount_usd", "status",
        "created_by", "created_at",
        "decided_by", "decided_at", "decision_note",
        "paid_by", "paid_at", "payment_reference"
      ],
      "additionalProperties": false,
      "properties": {
        "id": { "type": "string" },
        "nonprofit_id": { "type": "string" },
        "participant_id": { "type": "string" },
        "fund_id": { "type": "string" },
        "purpose": { "type": "string" },
        "amount_cents": { "type": "integer", "minimum": 1 },
        "amount_usd": { "type": "string" },
        "status": { "type": "string", "enum": ["Pending", "Approved", "Rejected", "Paid"] },
        "created_by": { "type": "string" },
        "created_at": { "type": "string", "format": "date-time" },
        "decided_by": { "type": ["string", "null"] },
        "decided_at": { "type": ["string", "null"], "format": "date-time" },
        "decision_note": { "type": ["string", "null"] },
        "paid_by": { "type": ["string", "null"] },
        "paid_at": { "type": ["string", "null"], "format": "date-time" },
        "payment_reference": { "type": ["string", "null"] }
      }
    }
  }
}

```

### Tool Schemas

#### 1. `list_participants`

```json
{
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "search": { "type": "string", "minLength": 1, "maxLength": 100 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["participants"],
    "additionalProperties": false,
    "properties": {
      "participants": { "type": "array", "items": { "$ref": "#/$defs/Participant" } }
    }
  }
}

```

#### 2. `list_funds`

```json
{
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {}
  },
  "outputSchema": {
    "type": "object",
    "required": ["funds"],
    "additionalProperties": false,
    "properties": {
      "funds": { "type": "array", "items": { "$ref": "#/$defs/FundSummary" } }
    }
  }
}

```

#### 3. `get_funding_summary`

```json
{
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "fund_id": { "type": "string", "minLength": 1 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["nonprofit_id", "funds", "totals"],
    "additionalProperties": false,
    "properties": {
      "nonprofit_id": { "type": "string" },
      "funds": { "type": "array", "items": { "$ref": "#/$defs/FundSummary" } },
      "totals": { "$ref": "#/$defs/BalanceSummary" }
    }
  }
}

```

#### 4. `create_assistance_request`

```json
{
  "inputSchema": {
    "type": "object",
    "required": ["participant_id", "fund_id", "purpose", "amount_usd"],
    "additionalProperties": false,
    "properties": {
      "participant_id": { "type": "string", "minLength": 1 },
      "fund_id": { "type": "string", "minLength": 1 },
      "purpose": { "type": "string", "minLength": 1, "maxLength": 500 },
      "amount_usd": {
        "type": "string",
        "pattern": "^\\d+(\\.\\d{1,2})?$",
        "description": "Positive USD amount with up to 2 decimal places (e.g. '300' or '300.00')."
      }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["request"],
    "additionalProperties": false,
    "properties": {
      "request": { "$ref": "#/$defs/AssistanceRequest" }
    }
  }
}

```

#### 5. `list_assistance_requests`

```json
{
  "inputSchema": {
    "type": "object",
    "additionalProperties": false,
    "properties": {
      "status": { "type": "string", "enum": ["Pending", "Approved", "Rejected", "Paid"] },
      "fund_id": { "type": "string", "minLength": 1 },
      "participant_id": { "type": "string", "minLength": 1 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["requests"],
    "additionalProperties": false,
    "properties": {
      "requests": { "type": "array", "items": { "$ref": "#/$defs/AssistanceRequest" } }
    }
  }
}

```

#### 6. `get_assistance_request`

```json
{
  "inputSchema": {
    "type": "object",
    "required": ["request_id"],
    "additionalProperties": false,
    "properties": {
      "request_id": { "type": "string", "minLength": 1 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["request"],
    "additionalProperties": false,
    "properties": {
      "request": { "$ref": "#/$defs/AssistanceRequest" }
    }
  }
}

```

#### 7. `approve_assistance_request`

```json
{
  "inputSchema": {
    "type": "object",
    "required": ["request_id"],
    "additionalProperties": false,
    "properties": {
      "request_id": { "type": "string", "minLength": 1 },
      "decision_note": { "type": "string", "minLength": 1, "maxLength": 500 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["request", "fund"],
    "additionalProperties": false,
    "properties": {
      "request": { "$ref": "#/$defs/AssistanceRequest" },
      "fund": { "$ref": "#/$defs/FundSummary" }
    }
  }
}

```

#### 8. `reject_assistance_request`

```json
{
  "inputSchema": {
    "type": "object",
    "required": ["request_id"],
    "additionalProperties": false,
    "properties": {
      "request_id": { "type": "string", "minLength": 1 },
      "decision_note": { "type": "string", "minLength": 1, "maxLength": 500 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["request"],
    "additionalProperties": false,
    "properties": {
      "request": { "$ref": "#/$defs/AssistanceRequest" }
    }
  }
}

```

#### 9. `record_payment`

```json
{
  "inputSchema": {
    "type": "object",
    "required": ["request_id"],
    "additionalProperties": false,
    "properties": {
      "request_id": { "type": "string", "minLength": 1 },
      "payment_reference": { "type": "string", "minLength": 1, "maxLength": 100 }
    }
  },
  "outputSchema": {
    "type": "object",
    "required": ["request", "fund"],
    "additionalProperties": false,
    "properties": {
      "request": { "$ref": "#/$defs/AssistanceRequest" },
      "fund": { "$ref": "#/$defs/FundSummary" }
    }
  }
}

```
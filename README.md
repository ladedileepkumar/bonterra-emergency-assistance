# Emergency Assistance Funding — MCP Server

Headless local MCP server (`mcp==2.3.0`, Python 3.11+, `uv`, SQLite) enabling nonprofit staff to submit, approve/reject, pay, and summarize emergency assistance requests with exact USD cent math, atomic fund reservations, role-based permissions, and tenant isolation.

See [`docs/SPEC.md`](docs/SPEC.md) for the full specification, data model, tool schemas, OAuth production security design, revisions, and requirement-to-test traceability.

---

## Setup, Run & Verification Commands

```bash
# 1. Install pinned dependencies
uv sync

# 2. Initialize / reset local SQLite DB with deterministic seed fixtures (2 nonprofits)
uv run bonterra-reset

# 3. Start the MCP server over stdio (requires BONTERRA_STAFF_ID; fails cleanly if DB is uninitialized)
BONTERRA_STAFF_ID=staff-cb-cw-1 uv run bonterra-serve
# PowerShell:
# $env:BONTERRA_STAFF_ID="staff-cb-cw-1"; uv run bonterra-serve

# 4. Run reproducible end-to-end MCP client demo (case worker -> program manager -> finance staff)
uv run bonterra-demo

# 5. Run automated tests, linter, and static type checker
uv run pytest -v
uv run ruff check .
uv run basedpyright
```

**Environment Variables:**
* `BONTERRA_STAFF_ID` *(required for tool calls)*: Fixture identity resolved server-side against `staff_users` (`staff-cb-cw-1`, `staff-cb-pm-1`, `staff-cb-pm-2`, `staff-cb-fin-1`, `staff-hh-cw-1`, `staff-hh-pm-1`, `staff-hh-fin-1`).
* `BONTERRA_DB_PATH` *(optional)*: SQLite file path (defaults to `data/assistance.db`).

### Sample MCP Stdio Client Configuration

```json
{
  "mcpServers": {
    "emergency-assistance-case-worker": {
      "command": "uv",
      "args": ["run", "bonterra-serve"],
      "env": {
        "BONTERRA_STAFF_ID": "staff-cb-cw-1",
        "BONTERRA_DB_PATH": "data/assistance.db"
      }
    }
  }
}
```

---

## Verification Results & Competing Approval Protection

**Actual Run Results (2026-12-03):**
* `uv run pytest -v`: **40 passed in 19.57s** (34 service/validation tests, 3 multi-threaded concurrency tests, 3 real stdio MCP end-to-end tests).
* `uv run bonterra-demo`: **Passed** — discovered all 9 tools, created a `$300.00` request on `fund-cb-housing` (`$10,000.00`), approved (`$300.00` committed / `$9,700.00` available), and paid (`$0.00` committed / `$300.00` paid / `$9,700.00` available).
* `uv run ruff check .` and `uv run basedpyright`: **0 errors, 0 warnings**.

**How Competing Approvals Are Protected & Verified:**
`reset_database()` enables SQLite WAL mode, and `connect()` configures `busy_timeout = 5000`, `foreign_keys = ON`, and explicit transactions (`isolation_level = None`). `approve_assistance_request()` acquires a write lock up front via `BEGIN IMMEDIATE` before reading status or balances, then executes a guarded conditional `UPDATE funds SET committed_cents = committed_cents + ? WHERE ... AND (allocated_cents - committed_cents - paid_cents) >= ?`. A table-level `CHECK (committed_cents + paid_cents <= allocated_cents)` acts as a database-enforced backstop.

`tests/test_concurrency.py` verifies this across separate SQLite connections synchronized with `threading.Barrier`:
* Two managers (`staff-cb-pm-1`, `staff-cb-pm-2`) simultaneously approving two `$600` requests against a `$1,000` fund (1 succeeds, 1 fails with `INSUFFICIENT_FUNDS`, `$400` available).
* A 5-way `$300` race against `$1,000` (3 succeed, 2 fail).
* Simultaneous duplicate approval and payment races on the same request (1 succeeds, 1 fails with `INVALID_STATE_TRANSITION`).

---

## AI-Assisted Workflow Evidence

1. **Specification & Requirements (Scope & Money Input Trade-off)**
   * **Context / Prompt:** Requested an initial design before drafting `docs/SPEC.md` and steered scope to stay within the 3-hour cap: *"Let's go with amount_usd string on input... Let's skip the optional idempotency_key on create_assistance_request... include 2 program managers in the first nonprofit."*
   * **Resulting Output / Change:** AI initially proposed an optional `idempotency_key` on creation; trimmed it out of `docs/SPEC.md` (documenting it under limitations), standardized strict `Decimal` USD string parsing with dual `amount_cents`/`amount_usd` outputs, and added `staff-cb-pm-2` to the seed fixtures.
   * **Independent Check:** Reviewed `docs/SPEC.md` against all 9 brief sections before committing, then verified all 23 parametrized USD parsing cases in `tests/test_service.py`.

2. **Implementation & Code Review (SQLite WAL Placement)**
   * **Context / Prompt:** After reviewing T1/T2 code, instructed: *"connect() is running PRAGMA journal_mode = WAL on every connection, even in verify_database_ready(). Since WAL mode persists in SQLite once set, let's move that to reset_database()."*
   * **Resulting Output / Change:** Moved `PRAGMA journal_mode = WAL` into `reset_database()` ahead of `immediate_transaction(conn)` and fixed a minor `ruff` `SIM117` nested-`with` warning.
   * **Independent Check:** Verified `PRAGMA journal_mode` returns `wal` in `test_concurrency.py`, confirmed `verify_database_ready()` does not create or mutate missing DB files, and re-ran `ruff check .` and `basedpyright` cleanly.

3. **Debugging & Verification (Windows Subprocess Environment)**
   * **Context / Prompt:** Ran `uv run pytest -v` on Windows after wiring T4; `test_ac09_cli_serve_exits_nonzero_on_uninitialized_db` failed with `OSError: [WinError 10106]` because the AI-generated `subprocess.run(..., env={...})` passed a bare `env` dict omitting `SYSTEMROOT`.
   * **Resulting Output / Change:** Merged `os.environ` into the test subprocess environment and ran `ruff check --fix` for import sorting.
   * **Independent Check:** Re-ran `uv run pytest -v` (40/40 passed), `uv run bonterra-demo` (end-to-end pass), `uv run ruff check .`, and `uv run basedpyright` (0 errors).

---

## Time Spent, Known Limitations & Next Priorities

* **Actual Active Time Spent:** ~2 hours 35 minutes (within the 3-hour cap).
* **Known Limitations:**
  * Request creation is not idempotent on network retries (no `idempotency_key` yet).
  * Local fixture authentication via `BONTERRA_STAFF_ID` over `stdio` only (no HTTP/OAuth server or multi-role staff users).
  * Single currency (USD), full-amount simulated payments only, no pagination on list endpoints, and no dedicated immutable audit-log table beyond request columns.
* **Next Priorities:**
  1. Add optional `(nonprofit_id, idempotency_key)` deduplication on `create_assistance_request`.
  2. Add cursor pagination to `list_participants` and `list_assistance_requests`, plus an append-only audit event table.
  3. Implement Streamable HTTP transport with OAuth 2.1 JWT validation (RFC 9728/8707) and IdP-to-nonprofit/role mapping per `docs/SPEC.md` Section 8.
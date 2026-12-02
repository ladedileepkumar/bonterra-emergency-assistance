"""SQLite connection management, schema DDL, seed/reset, and startup readiness guard."""

from __future__ import annotations

import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DB_PATH_ENV = "BONTERRA_DB_PATH"
DEFAULT_DB_PATH = Path("data/assistance.db")
BUSY_TIMEOUT_MS = 5000

REQUIRED_TABLES: frozenset[str] = frozenset(
    {
        "nonprofits",
        "staff_users",
        "participants",
        "funds",
        "assistance_requests",
    }
)

SCHEMA_DDL = """
CREATE TABLE nonprofits (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE staff_users (
    id TEXT PRIMARY KEY,
    nonprofit_id TEXT NOT NULL REFERENCES nonprofits(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('case_worker', 'program_manager', 'finance_staff'))
);

CREATE TABLE participants (
    id TEXT PRIMARY KEY,
    nonprofit_id TEXT NOT NULL REFERENCES nonprofits(id),
    name TEXT NOT NULL
);

CREATE INDEX idx_participants_nonprofit_name
    ON participants (nonprofit_id, name);

CREATE TABLE funds (
    id TEXT PRIMARY KEY,
    nonprofit_id TEXT NOT NULL REFERENCES nonprofits(id),
    name TEXT NOT NULL,
    allocated_cents INTEGER NOT NULL,
    committed_cents INTEGER NOT NULL,
    paid_cents INTEGER NOT NULL,
    CHECK (
        allocated_cents >= 0
        AND committed_cents >= 0
        AND paid_cents >= 0
        AND committed_cents + paid_cents <= allocated_cents
    )
);

CREATE TABLE assistance_requests (
    id TEXT PRIMARY KEY,
    nonprofit_id TEXT NOT NULL REFERENCES nonprofits(id),
    participant_id TEXT NOT NULL REFERENCES participants(id),
    fund_id TEXT NOT NULL REFERENCES funds(id),
    purpose TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    status TEXT NOT NULL CHECK (status IN ('Pending', 'Approved', 'Rejected', 'Paid')),
    created_by TEXT NOT NULL REFERENCES staff_users(id),
    created_at TEXT NOT NULL,
    decided_by TEXT REFERENCES staff_users(id),
    decided_at TEXT,
    decision_note TEXT,
    paid_by TEXT REFERENCES staff_users(id),
    paid_at TEXT,
    payment_reference TEXT
);

CREATE INDEX idx_requests_nonprofit_status_created
    ON assistance_requests (nonprofit_id, status, created_at);
"""

SEED_NONPROFITS: tuple[tuple[str, str], ...] = (
    ("np-bridge", "Community Bridge"),
    ("np-harbor", "Harbor Hope Network"),
)

SEED_STAFF_USERS: tuple[tuple[str, str, str, str], ...] = (
    ("staff-cb-cw-1", "np-bridge", "Maya Lin", "case_worker"),
    ("staff-cb-pm-1", "np-bridge", "Elena Patel", "program_manager"),
    ("staff-cb-pm-2", "np-bridge", "Marcus Cole", "program_manager"),
    ("staff-cb-fin-1", "np-bridge", "David Okafor", "finance_staff"),
    ("staff-hh-cw-1", "np-harbor", "Sofia Alvarez", "case_worker"),
    ("staff-hh-pm-1", "np-harbor", "Liam Chen", "program_manager"),
    ("staff-hh-fin-1", "np-harbor", "Priya Nair", "finance_staff"),
)

SEED_PARTICIPANTS: tuple[tuple[str, str, str], ...] = (
    ("part-cb-1", "np-bridge", "Jordan Rivera"),
    ("part-cb-2", "np-bridge", "Aisha Brooks"),
    ("part-hh-1", "np-harbor", "Carlos Mendez"),
)

SEED_FUNDS: tuple[tuple[str, str, str, int, int, int], ...] = (
    ("fund-cb-housing", "np-bridge", "Housing & Rent Relief", 1_000_000, 0, 0),
    ("fund-cb-utilities", "np-bridge", "Utility & Transit Aid", 100_000, 0, 0),
    ("fund-hh-emergency", "np-harbor", "Harbor Emergency Fund", 500_000, 0, 0),
)


class DatabaseNotInitializedError(RuntimeError):
    """Raised when normal startup or access targets an uninitialized database."""


@dataclass(frozen=True, slots=True)
class SeedSummary:
    """Counts recorded after a database reset and seed."""

    db_path: Path
    nonprofits: int
    staff_users: int
    participants: int
    funds: int


def get_db_path(explicit_path: str | Path | None = None) -> Path:
    """Resolve the SQLite database path from argument, env var, or default."""
    if explicit_path is not None:
        return Path(explicit_path)
    env_value = os.environ.get(DB_PATH_ENV, "").strip()
    if env_value:
        return Path(env_value)
    return DEFAULT_DB_PATH


def connect(db_path: Path, *, create_if_missing: bool = False) -> sqlite3.Connection:
    """Open a SQLite connection with explicit transactions, busy_timeout, and FKs."""
    if not create_if_missing and not db_path.is_file():
        raise DatabaseNotInitializedError(
            f"Database file not found at '{db_path}'. "
            "Run 'uv run bonterra-reset' to initialize and seed the database."
        )

    conn = sqlite3.connect(
        str(db_path),
        timeout=BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys = ON")
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a block inside an explicit SQLite BEGIN IMMEDIATE transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def verify_database_ready(db_path: Path) -> None:
    """Verify the DB exists, has all required tables, and contains seeded tenants.

    Never creates or mutates the database file.
    """
    if not db_path.is_file() or db_path.stat().st_size == 0:
        raise DatabaseNotInitializedError(
            f"Database at '{db_path}' does not exist or is empty. "
            "Run 'uv run bonterra-reset' before starting the server."
        )

    try:
        with closing(connect(db_path, create_if_missing=False)) as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            existing_tables = {str(row["name"]) for row in rows}
            missing = sorted(REQUIRED_TABLES - existing_tables)
            if missing:
                raise DatabaseNotInitializedError(
                    f"Database at '{db_path}' is missing required tables: {', '.join(missing)}. "
                    "Run 'uv run bonterra-reset' to initialize the schema."
                )

            nonprofit_row = conn.execute("SELECT COUNT(*) AS cnt FROM nonprofits").fetchone()
            staff_row = conn.execute("SELECT COUNT(*) AS cnt FROM staff_users").fetchone()
            nonprofit_count = int(nonprofit_row["cnt"]) if nonprofit_row is not None else 0
            staff_count = int(staff_row["cnt"]) if staff_row is not None else 0
            if nonprofit_count == 0 or staff_count == 0:
                raise DatabaseNotInitializedError(
                    f"Database at '{db_path}' is not seeded. "
                    "Run 'uv run bonterra-reset' to seed fixture data."
                )
    except DatabaseNotInitializedError:
        raise
    except sqlite3.DatabaseError as exc:
        raise DatabaseNotInitializedError(
            f"Database at '{db_path}' could not be read ({exc}). "
            "Run 'uv run bonterra-reset' to recreate it."
        ) from exc


def reset_database(db_path: Path) -> SeedSummary:
    """Drop and recreate all tables and insert deterministic synthetic seed data."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path, create_if_missing=True)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        with immediate_transaction(conn):
            conn.execute("DROP TABLE IF EXISTS assistance_requests")
            conn.execute("DROP TABLE IF EXISTS funds")
            conn.execute("DROP TABLE IF EXISTS participants")
            conn.execute("DROP TABLE IF EXISTS staff_users")
            conn.execute("DROP TABLE IF EXISTS nonprofits")

            for statement in SCHEMA_DDL.strip().split(";"):
                sql = statement.strip()
                if sql:
                    conn.execute(sql)

            conn.executemany(
                "INSERT INTO nonprofits (id, name) VALUES (?, ?)",
                SEED_NONPROFITS,
            )
            conn.executemany(
                "INSERT INTO staff_users (id, nonprofit_id, name, role) VALUES (?, ?, ?, ?)",
                SEED_STAFF_USERS,
            )
            conn.executemany(
                "INSERT INTO participants (id, nonprofit_id, name) VALUES (?, ?, ?)",
                SEED_PARTICIPANTS,
            )
            conn.executemany(
                """
                INSERT INTO funds (
                    id, nonprofit_id, name, allocated_cents, committed_cents, paid_cents
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                SEED_FUNDS,
            )

    summary = SeedSummary(
        db_path=db_path,
        nonprofits=len(SEED_NONPROFITS),
        staff_users=len(SEED_STAFF_USERS),
        participants=len(SEED_PARTICIPANTS),
        funds=len(SEED_FUNDS),
    )
    logger.info(
        "Reset and seeded database at %s (%d nonprofits, %d staff, %d participants, %d funds)",
        summary.db_path,
        summary.nonprofits,
        summary.staff_users,
        summary.participants,
        summary.funds,
    )
    return summary

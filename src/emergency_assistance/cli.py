"""CLI entry points for database reset/seed and MCP server startup."""

from __future__ import annotations

import logging
import sys

from emergency_assistance.db import (
    DatabaseNotInitializedError,
    get_db_path,
    reset_database,
    verify_database_ready,
)

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Route all application logs exclusively to stderr so stdout stays clean for MCP."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )


def reset_main() -> None:
    """Initialize/reset the SQLite database and load synthetic seed fixtures."""
    configure_logging()
    db_path = get_db_path()
    try:
        reset_database(db_path)
    except Exception as exc:
        logger.error("Failed to reset database at %s: %s", db_path, exc)
        sys.exit(1)


def serve_main() -> None:
    """Verify database readiness and launch the stdio MCP server (wired in T4)."""
    configure_logging()
    db_path = get_db_path()
    try:
        verify_database_ready(db_path)
    except DatabaseNotInitializedError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    logger.error(
        "Database at %s is initialized, but MCP server wiring is pending T4.",
        db_path,
    )
    sys.exit(1)

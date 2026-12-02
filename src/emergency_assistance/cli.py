"""CLI entry points for database reset/seed and MCP stdio server startup."""

from __future__ import annotations

import logging
import sys

from emergency_assistance.db import (
    DatabaseNotInitializedError,
    get_db_path,
    reset_database,
    verify_database_ready,
)
from emergency_assistance.server import create_mcp_server

logger = logging.getLogger(__name__)


def configure_logging() -> None:
    """Route all application and SDK logs exclusively to stderr so stdout stays pure JSON-RPC."""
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
    """Verify database readiness and launch the stdio MCP server."""
    configure_logging()
    db_path = get_db_path()
    try:
        verify_database_ready(db_path)
    except DatabaseNotInitializedError as exc:
        logger.error("%s", exc)
        sys.exit(1)

    logger.info("Starting Emergency Assistance MCP stdio server using database at %s", db_path)
    server = create_mcp_server(db_path)
    server.run(transport="stdio")


if __name__ == "__main__":
    serve_main()
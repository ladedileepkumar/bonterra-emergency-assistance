"""Automated end-to-end tests exercising the MCP server over real stdio transport."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent

from emergency_assistance.db import DB_PATH_ENV, reset_database
from emergency_assistance.models import ErrorPayload
from emergency_assistance.service import STAFF_ID_ENV

EXPECTED_TOOLS: frozenset[str] = frozenset(
    {
        "list_participants",
        "list_funds",
        "get_funding_summary",
        "create_assistance_request",
        "list_assistance_requests",
        "get_assistance_request",
        "approve_assistance_request",
        "reject_assistance_request",
        "record_payment",
    }
)

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "list_participants",
        "list_funds",
        "get_funding_summary",
        "list_assistance_requests",
        "get_assistance_request",
    }
)


def _server_params(db_path: Path, staff_id: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "emergency_assistance.cli"],
        env={
            DB_PATH_ENV: str(db_path.resolve()),
            STAFF_ID_ENV: staff_id,
        },
    )


def _extract_error_payload(result: CallToolResult) -> ErrorPayload:
    assert result.is_error is True
    assert result.structured_content is None
    assert len(result.content) >= 1
    first_block = result.content[0]
    assert isinstance(first_block, TextContent)

    # mcp==2.3.0 prefixes ToolError text with "Error executing tool <name>: "
    raw_text = first_block.text
    json_start = raw_text.find("{")
    assert json_start != -1, f"Expected JSON error payload, got: {raw_text!r}"
    parsed = json.loads(raw_text[json_start:])
    return ErrorPayload.model_validate(parsed)


def _require_structured(result: CallToolResult) -> dict[str, Any]:
    assert result.is_error is not True, f"Unexpected tool error: {result}"
    assert isinstance(result.structured_content, dict)
    return result.structured_content


def test_ac10_mcp_stdio_discovery_lifecycle_and_annotations(tmp_path: Path) -> None:
    """Verify tool discovery, schemas/annotations, stderr logging, and full AC-01 lifecycle."""
    db_path = tmp_path / "e2e_lifecycle.db"
    stderr_log = tmp_path / "server_stderr.log"
    reset_database(db_path)

    async def scenario() -> None:
        with open(stderr_log, "w", encoding="utf-8") as err_file:
            # 1. Case worker: discovery, schema/annotation checks, and create
            async with (
                stdio_client(_server_params(db_path, "staff-cb-cw-1"), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                tools_result = await session.list_tools()
                by_name = {tool.name: tool for tool in tools_result.tools}
                assert set(by_name.keys()) == EXPECTED_TOOLS

                for name, tool in by_name.items():
                    assert tool.input_schema is not None
                    assert tool.output_schema is not None
                    assert tool.annotations is not None
                    assert tool.annotations.open_world_hint is False
                    if name in READ_ONLY_TOOLS:
                        assert tool.annotations.read_only_hint is True
                    else:
                        assert tool.annotations.read_only_hint is False
                        assert tool.annotations.destructive_hint is False
                        assert tool.annotations.idempotent_hint is False

                create_res = await session.call_tool(
                    "create_assistance_request",
                    arguments={
                        "participant_id": "part-cb-1",
                        "fund_id": "fund-cb-housing",
                        "purpose": "Rent assistance via MCP",
                        "amount_usd": "300.00",
                    },
                )
                created = _require_structured(create_res)
                req = created["request"]
                request_id = str(req["id"])
                assert req["status"] == "Pending"
                assert req["amount_cents"] == 30_000
                assert req["amount_usd"] == "300.00"

                # Case worker cannot approve
                forbidden_res = await session.call_tool(
                    "approve_assistance_request",
                    arguments={"request_id": request_id},
                )
                err = _extract_error_payload(forbidden_res)
                assert err.error.code == "FORBIDDEN"

            # 2. Program manager: approve $300.00 -> committed $300.00, available $9,700.00
            async with (
                stdio_client(_server_params(db_path, "staff-cb-pm-1"), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                approve_res = await session.call_tool(
                    "approve_assistance_request",
                    arguments={"request_id": request_id, "decision_note": "Approved via MCP"},
                )
                approved = _require_structured(approve_res)
                assert approved["request"]["status"] == "Approved"
                assert approved["fund"]["committed_usd"] == "300.00"
                assert approved["fund"]["paid_usd"] == "0.00"
                assert approved["fund"]["available_usd"] == "9700.00"

                # Repeated approval fails with INVALID_STATE_TRANSITION
                retry_res = await session.call_tool(
                    "approve_assistance_request",
                    arguments={"request_id": request_id},
                )
                assert _extract_error_payload(retry_res).error.code == "INVALID_STATE_TRANSITION"

            # 3. Finance staff: record payment -> committed $0.00, paid $300.00, available $9,700.00
            async with (
                stdio_client(_server_params(db_path, "staff-cb-fin-1"), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                pay_res = await session.call_tool(
                    "record_payment",
                    arguments={"request_id": request_id},
                )
                paid = _require_structured(pay_res)
                assert paid["request"]["status"] == "Paid"
                assert str(paid["request"]["payment_reference"]).startswith("SIM-PAY-")

                # Payment retry fails cleanly
                retry_pay = await session.call_tool(
                    "record_payment",
                    arguments={"request_id": request_id},
                )
                assert _extract_error_payload(retry_pay).error.code == "INVALID_STATE_TRANSITION"

                # Final summary matches brief example
                summary_res = await session.call_tool(
                    "get_funding_summary",
                    arguments={"fund_id": "fund-cb-housing"},
                )
                summary = _require_structured(summary_res)
                housing = summary["funds"][0]
                assert housing["allocated_cents"] == 1_000_000
                assert housing["committed_cents"] == 0
                assert housing["paid_cents"] == 30_000
                assert housing["available_cents"] == 970_000
                assert housing["available_usd"] == "9700.00"

    asyncio.run(scenario())

    # Confirm logs were written to stderr without corrupting stdio JSON-RPC
    stderr_contents = stderr_log.read_text(encoding="utf-8")
    assert "Starting Emergency Assistance MCP stdio server" in stderr_contents


def test_mcp_stdio_auth_validation_and_cross_tenant_errors(tmp_path: Path) -> None:
    """Verify UNAUTHENTICATED, VALIDATION_ERROR, and cross-tenant NOT_FOUND over MCP."""
    db_path = tmp_path / "e2e_errors.db"
    stderr_log = tmp_path / "errors_stderr.log"
    reset_database(db_path)

    async def scenario() -> None:
        with open(stderr_log, "w", encoding="utf-8") as err_file:
            # Missing identity
            async with (
                stdio_client(_server_params(db_path, ""), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                res = await session.call_tool("list_funds", arguments={})
                assert _extract_error_payload(res).error.code == "UNAUTHENTICATED"

            # Unknown identity
            async with (
                stdio_client(_server_params(db_path, "staff-unknown"), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()
                res = await session.call_tool("list_funds", arguments={})
                assert _extract_error_payload(res).error.code == "UNAUTHENTICATED"

            # Invalid monetary input & cross-tenant fund isolation
            async with (
                stdio_client(_server_params(db_path, "staff-hh-cw-1"), errlog=err_file) as (r, w),
                ClientSession(r, w) as session,
            ):
                await session.initialize()

                bad_amount = await session.call_tool(
                    "create_assistance_request",
                    arguments={
                        "participant_id": "part-hh-1",
                        "fund_id": "fund-hh-emergency",
                        "purpose": "Bad amount test",
                        "amount_usd": "-25.00",
                    },
                )
                assert _extract_error_payload(bad_amount).error.code == "VALIDATION_ERROR"

                cross_tenant = await session.call_tool(
                    "get_funding_summary",
                    arguments={"fund_id": "fund-cb-housing"},
                )
                assert _extract_error_payload(cross_tenant).error.code == "NOT_FOUND"

    asyncio.run(scenario())


def test_ac09_cli_serve_exits_nonzero_on_uninitialized_db(tmp_path: Path) -> None:
    """Launching the server CLI against a missing DB logs to stderr and creates no file."""
    missing_db = tmp_path / "uninitialized.db"
    proc = subprocess.run(
        [sys.executable, "-m", "emergency_assistance.cli"],
        env={**os.environ, DB_PATH_ENV: str(missing_db), STAFF_ID_ENV: "staff-cb-cw-1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert proc.stdout == ""
    assert "bonterra-reset" in proc.stderr
    assert not missing_db.exists()
"""Reproducible MCP stdio client demo exercising multi-identity lifecycle end-to-end."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult

from emergency_assistance.db import DB_PATH_ENV, get_db_path, reset_database
from emergency_assistance.service import STAFF_ID_ENV


def _server_params(db_path: Path, staff_id: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "emergency_assistance.cli"],
        env={
            DB_PATH_ENV: str(db_path.resolve()),
            STAFF_ID_ENV: staff_id,
        },
    )


def _require_structured(result: CallToolResult, tool_name: str) -> dict[str, Any]:
    if result.is_error or not isinstance(result.structured_content, dict):
        raise RuntimeError(f"Tool '{tool_name}' failed unexpectedly: {result}")
    return result.structured_content


async def _run_demo(db_path: Path) -> None:
    print(f"=== Resetting & seeding database at {db_path} ===")
    reset_database(db_path)

    with open(os.devnull, "w", encoding="utf-8") as devnull:
        # 1. Case worker discovers tools and submits a $300.00 request
        print("\n--- Step 1: Case Worker (staff-cb-cw-1) discovers tools & creates request ---")
        async with (
            stdio_client(_server_params(db_path, "staff-cb-cw-1"), errlog=devnull) as (r, w),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            listed_tools = await session.list_tools()
            tool_names = [tool.name for tool in listed_tools.tools]
            print(f"Discovered {len(tool_names)} MCP tools: {', '.join(tool_names)}")

            create_res = await session.call_tool(
                "create_assistance_request",
                arguments={
                    "participant_id": "part-cb-1",
                    "fund_id": "fund-cb-housing",
                    "purpose": "Emergency rent assistance (brief scenario)",
                    "amount_usd": "300.00",
                },
            )
            created = _require_structured(create_res, "create_assistance_request")
            request_id = str(created["request"]["id"])
            print(
                f"Created request {request_id}: status={created['request']['status']}, "
                f"amount=${created['request']['amount_usd']}"
            )

        # 2. Program manager approves the request (reserves $300.00)
        print("\n--- Step 2: Program Manager (staff-cb-pm-1) approves request ---")
        async with (
            stdio_client(_server_params(db_path, "staff-cb-pm-1"), errlog=devnull) as (r, w),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            approve_res = await session.call_tool(
                "approve_assistance_request",
                arguments={
                    "request_id": request_id,
                    "decision_note": "Verified lease notice",
                },
            )
            approved = _require_structured(approve_res, "approve_assistance_request")
            fund = approved["fund"]
            print(
                f"Approved {request_id}: status={approved['request']['status']} | "
                f"fund committed=${fund['committed_usd']}, paid=${fund['paid_usd']}, "
                f"available=${fund['available_usd']}"
            )

        # 3. Finance staff records simulated payment and fetches final summary
        print("\n--- Step 3: Finance Staff (staff-cb-fin-1) records payment & fetches summary ---")
        async with (
            stdio_client(_server_params(db_path, "staff-cb-fin-1"), errlog=devnull) as (r, w),
            ClientSession(r, w) as session,
        ):
            await session.initialize()
            pay_res = await session.call_tool(
                "record_payment",
                arguments={
                    "request_id": request_id,
                    "payment_reference": "DEMO-PAY-0001",
                },
            )
            paid = _require_structured(pay_res, "record_payment")
            print(
                f"Paid {request_id}: status={paid['request']['status']}, "
                f"ref={paid['request']['payment_reference']}"
            )

            summary_res = await session.call_tool(
                "get_funding_summary",
                arguments={"fund_id": "fund-cb-housing"},
            )
            summary = _require_structured(summary_res, "get_funding_summary")
            print("\n=== Final Funding Summary (fund-cb-housing) ===")
            print(json.dumps(summary, indent=2))


def main() -> None:
    """Run the reproducible stdio MCP client demonstration."""
    db_path = get_db_path()
    asyncio.run(_run_demo(db_path))


if __name__ == "__main__":
    main()
"""Error investigation MCP tools for GCFR operational reporting."""

from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from typing import Any

from mcp.server.fastmcp import FastMCP

from teradata_gcfr_mcp.config import Settings
from teradata_gcfr_mcp.db import TDConnectionPool, execute_query

_DATE_RE: re.Pattern[str] = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_date(value: str) -> bool:
    return bool(_DATE_RE.match(value))


def _parse_stream_key(stream_key: str) -> int | dict[str, Any]:
    """Convert a stream_key string to int. Returns an error dict on bad input."""
    try:
        return int(stream_key)
    except ValueError:
        return {"error": f"Invalid stream_key {stream_key!r}: must be a numeric value."}


# ---------------------------------------------------------------------------
# Sync handler functions — testable without MCP machinery
# ---------------------------------------------------------------------------


def _handle_failed_processes(
    pool: TDConnectionPool,
    settings: Settings,
    date_from: str,
    date_to: str,
    stream_key: str | None,
    process_name: str | None,
) -> list[dict[str, Any]]:
    if not _valid_date(date_from) or not _valid_date(date_to):
        return [
            {
                "error": (
                    "Invalid date format — expected YYYY-MM-DD, "
                    f"got date_from={date_from!r} date_to={date_to!r}"
                )
            }
        ]

    sql = (
        f"SELECT * FROM {settings.GCFR_OPR_DB}.GCFR_RV_FailedProcessDetail"
        " WHERE Business_Date BETWEEN ? AND ?"
    )
    params: list[Any] = [date_from, date_to]

    if stream_key is not None:
        parsed = _parse_stream_key(stream_key)
        if isinstance(parsed, dict):
            return [parsed]
        sql += " AND Stream_Key = ?"
        params.append(parsed)

    if process_name is not None:
        sql += " AND Process_Name = ?"
        params.append(process_name)

    sql += " ORDER BY Business_Date DESC, Process_Name"
    return execute_query(
        pool, sql, params, max_rows=settings.GCFR_MAX_ROWS,
        date_window=(date_from, date_to),
    )


def _handle_error_log(
    pool: TDConnectionPool,
    settings: Settings,
    date_from: str,
    date_to: str,
    stream_key: str | None,
) -> list[dict[str, Any]]:
    if not _valid_date(date_from) or not _valid_date(date_to):
        return [
            {
                "error": (
                    "Invalid date format — expected YYYY-MM-DD, "
                    f"got date_from={date_from!r} date_to={date_to!r}"
                )
            }
        ]

    # GCFR_Error_Log is keyed by Process_Id / Stream_Key and timestamped via
    # Update_Date / Update_Ts — it has no Business_Date, Process_Name, or
    # Start/End_Date_Ts columns.
    sql = (
        f"SELECT Logger_Name, Error_Code, System_Defined_Code,"
        f" System_Defined_Msg, Calling_API, Calling_API_Step, Process_State,"
        f" Process_Id, Stream_Key, Stream_Id, Update_Date, Update_Ts"
        f" FROM {settings.GCFR_VIEW_DB}.GCFR_Error_Log"
        " WHERE Update_Date BETWEEN ? AND ?"
    )
    params: list[Any] = [date_from, date_to]

    if stream_key is not None:
        parsed = _parse_stream_key(stream_key)
        if isinstance(parsed, dict):
            return [parsed]
        sql += " AND Stream_Key = ?"
        params.append(parsed)

    sql += " ORDER BY Update_Date DESC, Update_Ts DESC"
    return execute_query(
        pool, sql, params, max_rows=settings.GCFR_MAX_ROWS,
        date_window=(date_from, date_to),
    )


def _handle_execution_log(
    pool: TDConnectionPool,
    settings: Settings,
    date_from: str,
    date_to: str,
    stream_key: str | None,
) -> list[dict[str, Any]]:
    if not _valid_date(date_from) or not _valid_date(date_to):
        return [
            {
                "error": (
                    "Invalid date format — expected YYYY-MM-DD, "
                    f"got date_from={date_from!r} date_to={date_to!r}"
                )
            }
        ]

    # GCFR_RV_ExecutionLog is keyed by Process_Id / Stream_Key and timestamped
    # via Update_Date / Update_Ts — it has no Business_Date, Process_Name, or
    # step-level columns. Exclude Sql_Text (CLOB) from default output.
    sql = (
        f"SELECT Update_Date, Update_Ts, Logger_Name, Message_Type, Stream_Key,"
        f" Stream_Id, Process_Id, Calling_API, Calling_API_Step,"
        f" Sql_Activity_Count, Execution_Text"
        f" FROM {settings.GCFR_OPR_DB}.GCFR_RV_ExecutionLog"
        " WHERE Update_Date BETWEEN ? AND ?"
    )
    params: list[Any] = [date_from, date_to]

    if stream_key is not None:
        parsed = _parse_stream_key(stream_key)
        if isinstance(parsed, dict):
            return [parsed]
        sql += " AND Stream_Key = ?"
        params.append(parsed)

    sql += " ORDER BY Update_Date DESC, Update_Ts DESC"
    return execute_query(
        pool, sql, params, max_rows=settings.GCFR_MAX_ROWS,
        date_window=(date_from, date_to),
    )


# ---------------------------------------------------------------------------
# MCP tool registration
# ---------------------------------------------------------------------------


def register(mcp: FastMCP, pool: TDConnectionPool, settings: Settings) -> None:
    """Register all error investigation tools with the FastMCP server."""

    @mcp.tool()
    async def gcfr_failed_processes(
        date_from: str | None = None,
        date_to: str | None = None,
        stream_key: str | None = None,
        process_name: str | None = None,
    ) -> list[dict[str, Any]]:
        """Show failed process instances with full error details.

        This is the first tool to use when investigating a batch failure.
        date_from and date_to default to yesterday and today respectively.
        Optionally filter by stream_key and/or process_name.
        """
        eff_from = date_from or (date.today() - timedelta(days=1)).isoformat()
        eff_to = date_to or date.today().isoformat()
        return await asyncio.to_thread(
            _handle_failed_processes,
            pool, settings, eff_from, eff_to, stream_key, process_name,
        )

    @mcp.tool()
    async def gcfr_error_log(
        date_from: str | None = None,
        date_to: str | None = None,
        stream_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Show raw error log entries for root cause investigation.

        Includes the calling API and step where the error occurred. Entries are
        dated by Update_Date/Update_Ts (when the error was logged); this view
        has no business-date or process-name columns, so filter by stream_key.
        date_from and date_to default to yesterday and today respectively.
        Optionally filter by stream_key.
        """
        eff_from = date_from or (date.today() - timedelta(days=1)).isoformat()
        eff_to = date_to or date.today().isoformat()
        return await asyncio.to_thread(
            _handle_error_log, pool, settings, eff_from, eff_to, stream_key
        )

    @mcp.tool()
    async def gcfr_execution_log(
        date_from: str | None = None,
        date_to: str | None = None,
        stream_key: str | None = None,
    ) -> list[dict[str, Any]]:
        """Show the execution / SQL activity log for detailed process debugging.

        Each row records the calling API, step, and executed statement text for a
        process run. Only populated when GCFR is running at debug level 2 or
        higher. Entries are dated by Update_Date/Update_Ts; this view has no
        business-date or process-name columns, so filter by stream_key. Sql_Text
        (CLOB) is excluded from output — ask separately if needed.
        date_from and date_to default to yesterday and today respectively.
        Optionally filter by stream_key.
        """
        eff_from = date_from or (date.today() - timedelta(days=1)).isoformat()
        eff_to = date_to or date.today().isoformat()
        return await asyncio.to_thread(
            _handle_execution_log,
            pool, settings, eff_from, eff_to, stream_key,
        )

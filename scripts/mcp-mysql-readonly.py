#!/usr/bin/env python
"""
Read-only MySQL MCP server (stdio).

Multiple MySQL databases can reuse this script via environment variables:
- MCP_TOOL_NAME: Exposed MCP tool name (e.g. mysql_query)
- MCP_DB_NAME: Display label for serverInfo and tool description
- MYSQL_*: Connection settings (MYSQL_HOST, MYSQL_PORT, MYSQL_USER, MYSQL_PASS, MYSQL_DB)

See gateway-config.example.json in the project root for configuration examples,
and scripts/requirements-mcp.txt for Python dependencies.
"""
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

# Force UTF-8 stdio so non-ASCII JSON payloads never break MCP clients on Windows (cp936/GBK).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8", newline="\n")
else:
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", newline="\n")

import mysql.connector


TOOL_NAME = os.environ.get("MCP_TOOL_NAME", "mysql_query")
DB_LABEL = os.environ.get("MCP_DB_NAME", os.environ.get("MYSQL_DB", "mysql"))
# Maximum rows returned per query to protect client context windows
MAX_ROWS = int(os.environ.get("MYSQL_MAX_ROWS", "500"))
# Static usage instructions returned during MCP initialize
INSTRUCTIONS = os.environ.get("MCP_INSTRUCTIONS", "")
# Maximum table names appended to dynamic initialize instructions
MAX_INSTRUCTION_TABLES = int(os.environ.get("MCP_INSTRUCTION_MAX_TABLES", "500"))
TOOL_DESCRIPTION = (
    f"[Python MySQL MCP / {DB_LABEL}] Run SELECT queries against MySQL (READ-ONLY)"
)

# Cached dynamic table list (refreshed when the MCP subprocess restarts)
_table_list_cache = None


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def serialize_value(value):
    if isinstance(value, (datetime, date)):
        return value.isoformat(sep=" ")
    if isinstance(value, timedelta):
        total_sec = int(value.total_seconds())
        sign = "-" if total_sec < 0 else ""
        total_sec = abs(total_sec)
        h, rem = divmod(total_sec, 3600)
        m, s = divmod(rem, 60)
        return f"{sign}{h:02d}:{m:02d}:{s:02d}"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def normalize_rows(rows):
    return [{key: serialize_value(value) for key, value in row.items()} for row in rows]


def strip_leading_comments(sql):
    current = sql.strip()
    while True:
        updated = re.sub(r"^/\*.*?\*/", "", current, flags=re.S).strip()
        updated = re.sub(r"^--[^\n]*(\n|$)", "", updated).strip()
        updated = re.sub(r"^#[^\n]*(\n|$)", "", updated).strip()
        if updated == current:
            return current
        current = updated


def assert_select_only(sql):
    cleaned = strip_leading_comments(sql)
    # Allow SELECT / WITH (CTE) / SHOW / EXPLAIN / DESCRIBE only
    if not re.match(r"^(select|with|show|explain|desc(ribe)?)\b", cleaned, re.I):
        raise ValueError(
            "Only SELECT / WITH ... SELECT / SHOW / EXPLAIN / DESCRIBE queries are allowed. "
            "This MCP is read-only and rejects INSERT, UPDATE, DELETE, and DDL."
        )
    # Reject SELECT ... INTO OUTFILE/DUMPFILE
    if re.search(r"\binto\s+(outfile|dumpfile)\b", cleaned, re.I):
        raise ValueError("SELECT ... INTO OUTFILE/DUMPFILE is not allowed.")
    # Reject multiple statements after stripping quoted string literals (including backslash escapes)
    without_literals = re.sub(r"'(?:\\.|[^'\\]|'')*'", "''", cleaned)
    without_literals = re.sub(r'"(?:\\.|[^"\\]|"")*"', '""', without_literals)
    if ";" in without_literals.rstrip(";"):
        raise ValueError("Multiple SQL statements are not allowed.")


def mysql_config():
    config = {
        "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.environ.get("MYSQL_PORT", "3306")),
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASS", ""),
        "database": os.environ.get("MYSQL_DB"),
        "charset": os.environ.get("MYSQL_CHARSET", "utf8mb4"),
        "connection_timeout": int(os.environ.get("MYSQL_CONNECT_TIMEOUT", "8")),
        "autocommit": True,
    }
    config["ssl_disabled"] = os.environ.get("MYSQL_SSL_DISABLED", "true").lower() != "false"
    config["use_pure"] = os.environ.get("MYSQL_USE_PURE", "true").lower() != "false"
    config["read_timeout"] = int(os.environ.get("MYSQL_READ_TIMEOUT", "30"))
    config["write_timeout"] = int(os.environ.get("MYSQL_WRITE_TIMEOUT", "30"))
    if os.environ.get("MYSQL_AUTH_PLUGIN"):
        config["auth_plugin"] = os.environ["MYSQL_AUTH_PLUGIN"]
    if os.environ.get("MYSQL_ALLOW_PUBLIC_KEY_RETRIEVAL"):
        config["allow_public_key_retrieval"] = (
            os.environ.get("MYSQL_ALLOW_PUBLIC_KEY_RETRIEVAL", "false").lower() == "true"
        )
    return config


def execute_query(sql):
    assert_select_only(sql)
    start = time.perf_counter()
    connection = mysql.connector.connect(**mysql_config())
    try:
        cursor = connection.cursor(dictionary=True)
        try:
            cursor.execute(sql)
            rows = normalize_rows(cursor.fetchmany(MAX_ROWS))
            truncated = False
            if len(rows) == MAX_ROWS and cursor.fetchone() is not None:
                truncated = True
                # Drain unread rows on unbuffered cursor before closing
                while cursor.fetchmany(1000):
                    pass
        finally:
            cursor.close()
        elapsed_ms = (time.perf_counter() - start) * 1000
        payload = {
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "elapsed_ms": round(elapsed_ms, 2),
        }
        if truncated:
            payload["hint"] = (
                f"Result exceeds {MAX_ROWS} rows; only the first {MAX_ROWS} rows were returned. "
                "Add LIMIT or narrow the query to see more."
            )
        elif not rows:
            payload["hint"] = (
                "No rows returned. Verify the table name (SHOW TABLES) "
                "and the WHERE conditions (DESCRIBE <table>)."
            )
        return {
            "content": [
                {"type": "text", "text": json.dumps(payload, ensure_ascii=False)},
            ],
            "isError": False,
        }
    finally:
        connection.close()


def dedupe_case_insensitive(entries):
    """Deduplicate tables differing only by case, preferring higher estimated row counts."""
    best = {}
    for name, rows in entries:
        key = name.lower()
        current = best.get(key)
        if current is None:
            best[key] = (name, rows)
            continue
        keep_new = rows > current[1] or (rows == current[1] and name == key and current[0] != key)
        if keep_new:
            best[key] = (name, rows)
    return sorted(best.keys())


def fetch_table_list():
    """Fetch non-empty tables and views for dynamic instructions (cached per process)."""
    global _table_list_cache
    if _table_list_cache is not None:
        return _table_list_cache
    try:
        connection = mysql.connector.connect(**mysql_config())
        try:
            cursor = connection.cursor()
            try:
                cursor.execute(
                    "SELECT table_name, IFNULL(table_rows, 1) "
                    "FROM information_schema.tables "
                    "WHERE table_schema = DATABASE() "
                    "AND (table_type = 'VIEW' OR (table_type = 'BASE TABLE' AND table_rows > 0)) "
                    "ORDER BY table_name"
                )
                entries = [(str(row[0]), int(row[1])) for row in cursor.fetchall()]
            finally:
                cursor.close()
        finally:
            connection.close()
        _table_list_cache = dedupe_case_insensitive(entries)
        return _table_list_cache
    except Exception as exc:
        print(f"[MCP] fetch table list failed, instructions degrade to static only: {exc}", file=sys.stderr)
        return None


def build_instructions():
    """Combine static instructions with dynamically discovered tables/views."""
    parts = []
    if INSTRUCTIONS:
        parts.append(INSTRUCTIONS)
    names = fetch_table_list()
    if names:
        if len(names) <= MAX_INSTRUCTION_TABLES:
            parts.append(
                f"Non-empty tables/views ({len(names)}): {', '.join(names)}"
            )
        else:
            shown = ", ".join(names[:MAX_INSTRUCTION_TABLES])
            parts.append(
                f"Non-empty tables/views: {len(names)} total, showing first "
                f"{MAX_INSTRUCTION_TABLES}: {shown} (use SHOW TABLES for the rest)"
            )
    return "\n".join(parts)


def tool_schema():
    return {
        "name": TOOL_NAME,
        "description": TOOL_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": (
                        "The SQL query to execute. Read-only constraints: only "
                        "SELECT / WITH ... SELECT / SHOW / EXPLAIN / DESCRIBE statements are accepted, "
                        "single statement only (INSERT/UPDATE/DELETE/DDL are rejected). "
                        f"At most {MAX_ROWS} rows are returned; excess rows are dropped and flagged "
                        "truncated=true, so prefer LIMIT on large tables. "
                        "Inspect structure first with SHOW CREATE TABLE <table> or DESCRIBE <table>."
                    ),
                }
            },
            "required": ["sql"],
            "additionalProperties": False,
        },
    }


def handle_request(request):
    method = request.get("method")
    request_id = request.get("id")

    if method == "initialize":
        result = {
            "protocolVersion": request.get("params", {}).get(
                "protocolVersion", "2025-03-26"
            ),
            "capabilities": {"resources": {}, "tools": {"listChanged": True}},
            "serverInfo": {"name": f"Python MySQL MCP ({DB_LABEL})", "version": "1.0.0"},
        }
        instructions = build_instructions()
        if instructions:
            result["instructions"] = instructions
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": [tool_schema()]}}

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}

    if method == "tools/call":
        params = request.get("params", {})
        if params.get("name") != TOOL_NAME:
            raise ValueError(f"Unknown tool: {params.get('name')}")
        sql = (params.get("arguments") or {}).get("sql")
        if not isinstance(sql, str) or not sql.strip():
            raise ValueError("sql argument is required")
        return {"jsonrpc": "2.0", "id": request_id, "result": execute_query(sql)}

    if method and method.startswith("notifications/"):
        return None

    raise ValueError(f"Unsupported method: {method}")


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        request = None
        try:
            request = json.loads(line)
            response = handle_request(request)
            if response is not None:
                send(response)
        except Exception as exc:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id") if isinstance(request, dict) else None,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )


if __name__ == "__main__":
    main()

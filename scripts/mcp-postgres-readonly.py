#!/usr/bin/env python
"""
Read-only PostgreSQL MCP server (stdio).

Dual-driver compatibility: prefers psycopg (v3) and falls back to psycopg2.
Multiple PostgreSQL databases can reuse this script via environment variables:
- MCP_TOOL_NAME: Exposed MCP tool name (e.g. postgres_query)
- MCP_DB_NAME: Display label for serverInfo and tool description
- PG_*: Connection settings (PG_HOST, PG_PORT, PG_USER, PG_PASS, PG_DB, PG_SCHEMA, PG_SSLMODE)

See gateway-config.example.json in the project root for configuration examples,
and scripts/requirements-mcp.txt for Python dependencies.
"""
import json
import os
import re
import sys
import time
from datetime import date, datetime, time as dt_time, timedelta
from decimal import Decimal
from uuid import UUID

# Force UTF-8 stdio so non-ASCII JSON payloads never break MCP clients on Windows (cp936/GBK).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8", newline="\n")
else:
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", newline="\n")

try:
    import psycopg
    from psycopg.rows import dict_row
    _DRIVER = "psycopg3"
except ImportError:
    psycopg = None
    dict_row = None
    try:
        import psycopg2
        import psycopg2.extras
        _DRIVER = "psycopg2"
    except ImportError:
        psycopg2 = None
        _DRIVER = None


TOOL_NAME = os.environ.get("MCP_TOOL_NAME", "postgres_query")
DB_LABEL = os.environ.get("MCP_DB_NAME", os.environ.get("PG_DB", "postgres"))
MAX_ROWS = int(os.environ.get("PG_MAX_ROWS", "500"))
STATEMENT_TIMEOUT_MS = int(os.environ.get("PG_STATEMENT_TIMEOUT_MS", "30000"))
INSTRUCTIONS = os.environ.get("MCP_INSTRUCTIONS", "")
MAX_INSTRUCTION_TABLES = int(os.environ.get("PG_INSTRUCTION_MAX_TABLES", "500"))
TOOL_DESCRIPTION = (
    f"[Python PostgreSQL MCP / {DB_LABEL}] Run SELECT queries against PostgreSQL (READ-ONLY)"
)

_table_list_cache = None

_FORBIDDEN_FUNCTIONS_RE = re.compile(
    r"\b(pg_read_file|pg_read_binary_file|pg_ls_dir|lo_import|lo_export|pg_stat_file)\s*\(",
    re.I,
)
_WRITE_KEYWORDS_RE = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|copy)\b",
    re.I,
)


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def serialize_value(value):
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, dt_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        total_sec = int(value.total_seconds())
        sign = "-" if total_sec < 0 else ""
        total_sec = abs(total_sec)
        h, rem = divmod(total_sec, 3600)
        m, s = divmod(rem, 60)
        return f"{sign}{h:02d}:{m:02d}:{s:02d}"
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, memoryview):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {str(k): serialize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [serialize_value(v) for v in value]
    return value


def normalize_rows(rows):
    return [{key: serialize_value(value) for key, value in row.items()} for row in rows]


def strip_leading_comments(sql):
    current = sql.strip()
    while True:
        updated = re.sub(r"^/\*.*?\*/", "", current, flags=re.S).strip()
        updated = re.sub(r"^--[^\n]*(\n|$)", "", updated).strip()
        if updated == current:
            return current
        current = updated


def _strip_literals(sql):
    """Strip single-quoted, double-quoted, and dollar-quoted literals before keyword/semicolon checks."""
    out = re.sub(r"\$([A-Za-z_][A-Za-z0-9_]*|)\$.*?\$\1\$", "''", sql, flags=re.S)
    out = re.sub(r"'(?:\\.|[^'\\]|'')*'", "''", out)
    out = re.sub(r'"(?:[^"]|"")*"', '""', out)
    return out


def assert_select_only(sql):
    cleaned = strip_leading_comments(sql)
    if not re.match(r"^(select|with|show|explain)\b", cleaned, re.I):
        raise ValueError(
            "Only SELECT / WITH ... SELECT / SHOW / EXPLAIN queries are allowed. "
            "This MCP is read-only and rejects INSERT, UPDATE, DELETE, and DDL."
        )
    without_literals = _strip_literals(cleaned)
    # Strip inline SQL comments before keyword checks
    no_comments = re.sub(r"/\*.*?\*/", " ", without_literals, flags=re.S)
    no_comments = re.sub(r"--[^\n]*", " ", no_comments)

    if ";" in no_comments.rstrip().rstrip(";"):
        raise ValueError("Multiple SQL statements are not allowed.")
    if re.search(r"\bcopy\b.*\b(to|from)\b", no_comments, re.I | re.S):
        raise ValueError("COPY statements are not allowed.")
    if re.search(r"\bselect\b.*\binto\b", no_comments, re.I | re.S):
        raise ValueError("SELECT ... INTO is not allowed.")
    if _FORBIDDEN_FUNCTIONS_RE.search(no_comments):
        raise ValueError("Server-side file access functions are not allowed.")
    if _WRITE_KEYWORDS_RE.search(no_comments):
        raise ValueError("Write/DDL keywords are not allowed in read-only queries.")


def _pg_connect():
    if _DRIVER is None:
        raise RuntimeError(
            "No PostgreSQL driver installed. Install psycopg[binary]>=3.2.0 or psycopg2-binary."
        )
    host = os.environ.get("PG_HOST", "127.0.0.1")
    port = int(os.environ.get("PG_PORT", "5432"))
    user = os.environ.get("PG_USER", "postgres")
    password = os.environ.get("PG_PASS", "")
    dbname = os.environ.get("PG_DB", "postgres")
    sslmode = os.environ.get("PG_SSLMODE", "").strip() or "prefer"
    connect_timeout = int(os.environ.get("PG_CONNECT_TIMEOUT", "8"))
    options = f"-c statement_timeout={STATEMENT_TIMEOUT_MS} -c default_transaction_read_only=on"

    if _DRIVER == "psycopg3":
        conn = psycopg.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            dbname=dbname,
            sslmode=sslmode,
            connect_timeout=connect_timeout,
            options=options,
            autocommit=True,
        )
        conn.read_only = True
        return conn

    conn = psycopg2.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=dbname,
        sslmode=sslmode,
        connect_timeout=connect_timeout,
        options=options,
    )
    conn.set_session(readonly=True, autocommit=True)
    return conn


def _dict_cursor(conn):
    if _DRIVER == "psycopg3":
        return conn.cursor(row_factory=dict_row)
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


def execute_query(sql):
    assert_select_only(sql)
    start = time.perf_counter()
    conn = _pg_connect()
    try:
        with _dict_cursor(conn) as cur:
            cur.execute(sql)
            raw_rows = cur.fetchmany(MAX_ROWS)
            rows = normalize_rows(raw_rows)
            truncated = False
            if len(rows) == MAX_ROWS and cur.fetchone() is not None:
                truncated = True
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
                "No rows returned. Verify the table name and WHERE conditions "
                "against information_schema.tables / information_schema.columns."
            )
        return {
            "content": [
                {"type": "text", "text": json.dumps(payload, ensure_ascii=False)},
            ],
            "isError": False,
        }
    finally:
        conn.close()


def _configured_schemas():
    raw = os.environ.get("PG_SCHEMA", "public")
    schemas = [s.strip() for s in raw.split(",") if s.strip()]
    return schemas or ["public"]


def fetch_table_list():
    """Fetch tables and views from configured schemas for dynamic instructions (cached per process)."""
    global _table_list_cache
    if _table_list_cache is not None:
        return _table_list_cache
    try:
        schemas = _configured_schemas()
        placeholders = ", ".join(["%s"] * len(schemas))
        query = (
            "SELECT table_schema, table_name "
            "FROM information_schema.tables "
            f"WHERE table_schema IN ({placeholders}) "
            "AND table_type IN ('BASE TABLE', 'VIEW') "
            "ORDER BY table_schema, table_name"
        )
        conn = _pg_connect()
        try:
            with conn.cursor() as cur:
                cur.execute(query, schemas)
                names = [
                    row[1] if len(schemas) == 1 and row[0] == "public" else f"{row[0]}.{row[1]}"
                    for row in cur.fetchall()
                ]
        finally:
            conn.close()
        _table_list_cache = names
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
            parts.append(f"Tables/views ({len(names)}): {', '.join(names)}")
        else:
            shown = ", ".join(names[:MAX_INSTRUCTION_TABLES])
            parts.append(
                f"Tables/views: {len(names)} total, showing first "
                f"{MAX_INSTRUCTION_TABLES}: {shown} (query information_schema.tables for the rest)"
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
                        "The PostgreSQL query to execute. Read-only constraints: only "
                        "SELECT / WITH ... SELECT / SHOW / EXPLAIN statements are accepted, "
                        "single statement only (INSERT/UPDATE/DELETE/DDL/COPY are rejected). "
                        f"At most {MAX_ROWS} rows are returned; excess rows are dropped and flagged "
                        "truncated=true, so prefer LIMIT on large tables. "
                        "Inspect structure using information_schema.columns."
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
            "serverInfo": {"name": f"Python PostgreSQL MCP ({DB_LABEL})", "version": "1.0.0"},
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

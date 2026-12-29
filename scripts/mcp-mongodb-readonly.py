#!/usr/bin/env python
"""
Read-only MongoDB MCP server (stdio).

Multiple MongoDB databases can reuse this script via environment variables:
- MCP_TOOL_NAME: Exposed MCP tool name (e.g. mongo_query)
- MCP_DB_NAME: Display label for serverInfo and tool description
- MONGO_URI or MONGO_HOST/PORT/USER/PASS/DB/AUTH_SOURCE: Connection settings

Supports only find / count / distinct / list_collections (no write operations).
See gateway-config.example.json in the project root for configuration examples.
"""
import json
import os
import sys
import time
from datetime import date, datetime
from decimal import Decimal
from urllib.parse import quote_plus

# Force UTF-8 stdio so non-ASCII JSON payloads never break MCP clients on Windows (cp936/GBK).
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stderr.reconfigure(encoding="utf-8", newline="\n")
else:
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", newline="\n")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", newline="\n")

from bson import ObjectId
from bson.decimal128 import Decimal128
from pymongo import MongoClient
from pymongo.errors import PyMongoError


TOOL_NAME = os.environ.get("MCP_TOOL_NAME", "mongo_query")
DB_LABEL = os.environ.get("MCP_DB_NAME", os.environ.get("MONGO_DB", "mongodb"))
MAX_LIMIT = int(os.environ.get("MONGO_MAX_LIMIT", "50"))
# Server-side timeout per operation (ms)
MAX_TIME_MS = int(os.environ.get("MONGO_MAX_TIME_MS", "30000"))
# Maximum distinct values returned
MAX_DISTINCT = int(os.environ.get("MONGO_MAX_DISTINCT", "1000"))
# Static usage instructions returned during MCP initialize
INSTRUCTIONS = os.environ.get("MCP_INSTRUCTIONS", "")
# Maximum collection names appended to dynamic initialize instructions
MAX_INSTRUCTION_COLLECTIONS = int(os.environ.get("MONGO_INSTRUCTION_MAX_COLLECTIONS", "200"))
TOOL_DESCRIPTION = (
    f"[Python MongoDB MCP / {DB_LABEL}] Read-only MongoDB queries (find/count/distinct/list_collections)"
)


def send(message):
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def serialize_value(value):
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal128):
        return str(value.to_decimal())
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {key: serialize_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [serialize_value(item) for item in value]
    return value


def parse_json_arg(value, field_name, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        return json.loads(text)
    raise ValueError(f"{field_name} must be a JSON object or JSON string")


def mongo_client():
    uri = os.environ.get("MONGO_URI", "").strip()
    if uri:
        return MongoClient(
            uri,
            serverSelectionTimeoutMS=int(os.environ.get("MONGO_CONNECT_TIMEOUT_MS", "8000")),
        )

    user = os.environ.get("MONGO_USER", "")
    password = os.environ.get("MONGO_PASS", "")
    host = os.environ.get("MONGO_HOST", "127.0.0.1")
    port = int(os.environ.get("MONGO_PORT", "27017"))
    database = os.environ.get("MONGO_DB", "")
    auth_source = os.environ.get("MONGO_AUTH_SOURCE", "admin")

    if user:
        # Percent-encode user/password in case they contain special URI characters
        uri = (
            f"mongodb://{quote_plus(user)}:{quote_plus(password)}"
            f"@{host}:{port}/{quote_plus(database)}?authSource={quote_plus(auth_source)}"
        )
    else:
        uri = f"mongodb://{host}:{port}/{quote_plus(database)}"

    return MongoClient(
        uri,
        serverSelectionTimeoutMS=int(os.environ.get("MONGO_CONNECT_TIMEOUT_MS", "8000")),
    )


def get_database(client):
    db_name = os.environ.get("MONGO_DB", "")
    if not db_name:
        raise ValueError("MONGO_DB is required when MONGO_URI does not include database name")
    return client[db_name]


def require_collection(arguments):
    collection = arguments.get("collection")
    if not isinstance(collection, str) or not collection.strip():
        raise ValueError("collection is required")
    return collection.strip()


# Cached dynamic collection list (refreshed when the MCP subprocess restarts)
_collection_list_cache = None


def fetch_collection_list():
    """Fetch collection names for dynamic instructions (cached per process)."""
    global _collection_list_cache
    if _collection_list_cache is not None:
        return _collection_list_cache
    try:
        client = mongo_client()
        try:
            _collection_list_cache = sorted(get_database(client).list_collection_names())
        finally:
            client.close()
        return _collection_list_cache
    except Exception as exc:
        print(f"[MCP] fetch collection list failed, instructions degrade to static only: {exc}", file=sys.stderr)
        return None


def build_instructions():
    """Combine static instructions with dynamically discovered collection names."""
    parts = []
    if INSTRUCTIONS:
        parts.append(INSTRUCTIONS)
    names = fetch_collection_list()
    if names:
        if len(names) <= MAX_INSTRUCTION_COLLECTIONS:
            parts.append(f"Collections ({len(names)}): {', '.join(names)}")
        else:
            shown = ", ".join(names[:MAX_INSTRUCTION_COLLECTIONS])
            parts.append(
                f"Collections: {len(names)} total, showing first "
                f"{MAX_INSTRUCTION_COLLECTIONS}: {shown} (use list_collections for the rest)"
            )
    return "\n".join(parts)


def execute_query(arguments):
    operation = (arguments.get("operation") or "find").strip().lower()
    start = time.perf_counter()
    client = mongo_client()

    try:
        db = get_database(client)

        if operation == "list_collections":
            names = sorted(db.list_collection_names(maxTimeMS=MAX_TIME_MS))
            payload = {"collections": names, "count": len(names)}
        elif operation == "count":
            collection_name = require_collection(arguments)
            filter_doc = parse_json_arg(arguments.get("filter"), "filter", {})
            count = db[collection_name].count_documents(filter_doc, maxTimeMS=MAX_TIME_MS)
            payload = {"collection": collection_name, "count": count, "filter": filter_doc}
        elif operation == "distinct":
            collection_name = require_collection(arguments)
            field = arguments.get("field")
            if not isinstance(field, str) or not field.strip():
                raise ValueError("field is required for distinct")
            field = field.strip()
            filter_doc = parse_json_arg(arguments.get("filter"), "filter", {})
            values = db[collection_name].distinct(field, filter_doc, maxTimeMS=MAX_TIME_MS)
            truncated = len(values) > MAX_DISTINCT
            payload = {
                "collection": collection_name,
                "field": field,
                "values": [serialize_value(v) for v in values[:MAX_DISTINCT]],
                "count": len(values),
                "truncated": truncated,
            }
            if truncated:
                payload["hint"] = (
                    f"Distinct values exceed {MAX_DISTINCT}; only the first {MAX_DISTINCT} were returned. "
                    "Narrow the filter to enumerate all values."
                )
            elif not values:
                payload["hint"] = (
                    "No distinct values. Verify the collection name (list_collections), "
                    "the field name and the filter; explore structure with find limit 1."
                )
        elif operation == "find":
            collection_name = require_collection(arguments)
            filter_doc = parse_json_arg(arguments.get("filter"), "filter", {})
            projection = parse_json_arg(arguments.get("projection"), "projection", None)
            sort_doc = parse_json_arg(arguments.get("sort"), "sort", None)
            limit = arguments.get("limit", 20)
            if not isinstance(limit, int):
                limit = int(limit)
            limit = max(1, min(limit, MAX_LIMIT))

            cursor = db[collection_name].find(filter_doc, projection, max_time_ms=MAX_TIME_MS)
            if sort_doc:
                cursor = cursor.sort(list(sort_doc.items()))
            rows = [serialize_value(row) for row in cursor.limit(limit)]
            payload = {
                "collection": collection_name,
                "filter": filter_doc,
                "limit": limit,
                "count": len(rows),
                "rows": rows,
            }
            if not rows:
                payload["hint"] = (
                    "No documents matched. Verify the collection name (list_collections), "
                    "the filter, or explore the document structure with find limit 1."
                )
        else:
            raise ValueError("operation must be one of: find, count, distinct, list_collections")

        elapsed_ms = (time.perf_counter() - start) * 1000
        return {
            "content": [
                {"type": "text", "text": json.dumps(payload, ensure_ascii=False)},
                {"type": "text", "text": f"Query execution time: {elapsed_ms:.2f} ms"},
            ],
            "isError": False,
        }
    finally:
        client.close()


def tool_schema():
    return {
        "name": TOOL_NAME,
        "description": TOOL_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["find", "count", "distinct", "list_collections"],
                    "description": "Read-only MongoDB operation",
                },
                "collection": {
                    "type": "string",
                    "description": "Collection name, required for find/count/distinct",
                },
                "field": {
                    "type": "string",
                    "description": "Field name for distinct operation, required when operation=distinct",
                },
                "filter": {
                    "type": "string",
                    "description": "JSON filter document, default {}",
                },
                "projection": {
                    "type": "string",
                    "description": "JSON projection document for find",
                },
                "sort": {
                    "type": "string",
                    "description": "JSON sort document for find, e.g. {\"_id\": -1}",
                },
                "limit": {
                    "type": "integer",
                    "description": f"Max documents to return for find, default 20, max {MAX_LIMIT}",
                },
            },
            "required": ["operation"],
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
            "serverInfo": {"name": f"Python MongoDB MCP ({DB_LABEL})", "version": "1.0.0"},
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
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("arguments must be an object")
        return {"jsonrpc": "2.0", "id": request_id, "result": execute_query(arguments)}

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
        except (PyMongoError, ValueError, json.JSONDecodeError) as exc:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id") if isinstance(request, dict) else None,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )
        except Exception as exc:  # noqa: BLE001
            send(
                {
                    "jsonrpc": "2.0",
                    "id": request.get("id") if isinstance(request, dict) else None,
                    "error": {"code": -32000, "message": str(exc)},
                }
            )


if __name__ == "__main__":
    main()

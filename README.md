# mcp-http-gateway

**English** | [简体中文](README_zh.md)

A zero-dependency (Python standard library only) **Streamable HTTP gateway** that aggregates local stdio [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) servers behind a single authenticated HTTP endpoint, bundled with **read-only MySQL & MongoDB MCP backends**, **role-based access control**, and a **single-file Web Admin Console**.

> Keep database credentials strictly on the server. AI clients connect with only a URL and API key — no local Python runtime, scripts, or database passwords required.

## Key Features

- **Zero Gateway Dependencies**: `mcp-http-gateway.py` uses only the Python standard library (`http.server`, `subprocess`, `threading`, `json`).
- **Credentials Stay Server-Side**: Clients receive only an HTTP endpoint + API key, never raw database passwords or scripts.
- **Bundled Read-Only DB Backends**:
  - `scripts/mcp-mysql-readonly.py` — Read-only MySQL (`SELECT` / `WITH` / `SHOW` / `EXPLAIN` / `DESCRIBE`), blocks `INTO OUTFILE`/`DUMPFILE` and multi-statement queries, row-cap truncation, and dynamic table discovery.
  - `scripts/mcp-mongodb-readonly.py` — Read-only MongoDB (`find` / `count` / `distinct` / `list_collections`), server-side timeout (`maxTimeMS`), limit caps, and dynamic collection discovery.
- **Declarative 2-Level Role Access Control (`dev` / `biz`)**: Control which backends each API key role can see and invoke via `"roles": ["dev", "biz"]` in `gateway-config.json`, plus optional tool-level filtering (`params._caller_role`) for custom multi-tool backends.
- **Built-in Web Admin Console (`/admin`)**: Separate admin password login, live DB credential editing with hot backend restart (no gateway downtime), one-click connectivity tests, API key creation/revocation (hot-reloaded on every request), and client config export.
- **Audit Log Rotation**: Automatic 10 MB log rotation for `mcp-gateway.log`.
- **Docker Ready**: Includes `Dockerfile` and `docker-compose.yml` with persistent `/data` volume.

## Architecture

```mermaid
flowchart LR
    C1["MCP Client (role=dev)"] -- "POST /mcp<br/>Bearer key / ?key=" --> GW
    C2["MCP Client (role=biz)"] -- "POST /mcp<br/>Bearer key / ?key=" --> GW
    Admin["Operator Browser"] -- "GET /admin<br/>X-Admin-Token" --> GW

    GW["mcp-http-gateway.py<br/>(HTTP :8787, zero deps)"]

    GW -- "stdio" --> MY["mcp-mysql-readonly.py"]
    GW -- "stdio" --> MG["mcp-mongodb-readonly.py"]
    GW -- "stdio pool" --> CUSTOM["Custom stdio MCP server(s)"]

    MY --> MyDB[("MySQL (read-only user)")]
    MG --> MgDB[("MongoDB (read-only user)")]
```

## Quick Start

### Option 1: Run Locally with Python

Requires Python 3.10+ (3.11 recommended).

```bash
# 1. Install dependencies for the bundled MySQL/MongoDB backends
pip install -r scripts/requirements-mcp.txt

# 2. Copy the config template and fill in your read-only DB credentials
cp gateway-config.example.json gateway-config.json

# 3. Start the gateway
python -u mcp-http-gateway.py
```

On Windows, you can also run `start-gateway.bat` (or `start-gateway.ps1`) after creating `gateway-config.json`.

On first startup, the gateway automatically generates:
- `mcp-gateway-keys.txt` — initial `dev` API key
- `admin-password.txt` — random password for `/admin` (also printed once in stdout)
- `client-config-*.json` — ready-to-share client configuration snippets

### Option 2: Run with Docker Compose

```bash
mkdir -p data
cp gateway-config.example.json data/gateway-config.json
# Edit data/gateway-config.json with your read-only DB credentials

docker compose up -d --build
docker compose logs -f
```

View the generated admin password and initial key inside `./data/`:
- `data/admin-password.txt`
- `data/mcp-gateway-keys.txt`

## Endpoints

| Method & Path | Auth | Description |
| --- | --- | --- |
| `POST /mcp` (or `POST /`) | API key (`Authorization: Bearer` or `?key=`) | Streamable HTTP JSON-RPC endpoint (supports single and batch requests) |
| `GET /health` | None | Health check (`200 ok`) |
| `GET /guide` (or `GET /`) | None | Dynamic service guide showing active backends and allowed roles |
| `GET /admin` | Admin session | Web Admin Console (single-file HTML, no external CDN) |
| `/admin/api/*` | `X-Admin-Token` | Admin APIs (isolated from external MCP API keys) |

## Client Configuration

**Recommended (`Authorization: Bearer` header):**

```json
{
  "mcpServers": {
    "mcp-http-gateway": {
      "url": "http://<GATEWAY_HOST>:8787/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_API_KEY>"
      }
    }
  }
}
```

**Alternative (for clients that do not support custom headers):**

```json
{
  "mcpServers": {
    "mcp-http-gateway": {
      "url": "http://<GATEWAY_HOST>:8787/mcp?key=<YOUR_API_KEY>"
    }
  }
}
```

## Role-Based Access Control & Custom Backends

Configure access per backend in `gateway-config.json` using the optional `roles` field (`"dev"` and/or `"biz"`):

```json
{
  "mcpServers": {
    "mysql-readonly": {
      "command": "python",
      "args": ["-u", "scripts/mcp-mysql-readonly.py"],
      "roles": ["dev", "biz"],
      "env": { "...": "..." }
    },
    "mongodb-readonly": {
      "command": "python",
      "args": ["-u", "scripts/mcp-mongodb-readonly.py"],
      "roles": ["dev"],
      "env": { "...": "..." }
    }
  }
}
```

- If `roles` is omitted on a standard backend, only `dev` keys can access it.
- For multi-tool stdio backends, set `"MCP_SERVER_KIND": "business"` in `env`. The gateway spawns a concurrent worker pool (`GATEWAY_BIZ_WORKERS`) and passes `params._caller_role` (`"dev"` or `"biz"`) so the backend can enforce tool-level filtering and field masking.
- API key lines in `mcp-gateway-keys.txt` follow the format:
  ```text
  mcp-0123456789abcdef # analytics-team | role=biz
  mcp-fedcba9876543210 # engineering | role=dev
  # mcp-aaaaaaaaaaaaaaaa # revoked-key | role=biz
  ```
  Comment out a line to revoke a key immediately without restarting the gateway.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `GATEWAY_CONFIG` | `<DATA_DIR>/gateway-config.json` | Path to backend configuration JSON |
| `GATEWAY_DATA_DIR` | Script directory | Runtime directory for config, keys, admin password, and logs |
| `GATEWAY_PORT` | `8787` | HTTP listening port |
| `GATEWAY_PUBLIC_URL` | `http://<lan_ip>:<port>` | Base URL displayed in `/guide` and exported client configs |
| `GATEWAY_KEYS` | `<DATA_DIR>/mcp-gateway-keys.txt` | Path to API keys file |
| `GATEWAY_LOG` | `<DATA_DIR>/mcp-gateway.log` | Path to audit log file |
| `GATEWAY_TIMEOUT` | `90` | Per-request backend timeout in seconds |
| `GATEWAY_ADMIN_PASSWORD` | `<DATA_DIR>/admin-password.txt` | Path to admin password file |
| `GATEWAY_SERVER_NAME` | `mcp-http-gateway` | Name returned in MCP `serverInfo.name` and exported configs |
| `GATEWAY_KEY_PREFIX` | `mcp-` | Prefix for auto-generated API keys |
| `GATEWAY_INSTRUCTIONS` | *(auto-generated)* | Override MCP `initialize` instructions |
| `GATEWAY_BIZ_WORKERS` | `3` | Worker pool size for `MCP_SERVER_KIND=business` backends (1–8) |

## Security Considerations

1. **Always use read-only database accounts**: Regex-based SQL filtering (`SELECT`/`WITH`/`SHOW`/`EXPLAIN`/`DESCRIBE`) is defense-in-depth, **not** a substitute for database-level least privilege (`SELECT` only, resource/timeout limits, no `FILE` privilege).
2. **Use HTTPS in production or cross-network deployments**: The gateway speaks plain HTTP. Place it behind an HTTPS reverse proxy (e.g., Nginx, Caddy, or Traefik) whenever traffic crosses untrusted networks.
3. **Prefer `Authorization: Bearer` over `?key=`**: Query string keys can appear in reverse-proxy access logs or browser histories.
4. **Restrict `/admin` access**: Do not expose `/admin` or `/admin/api/*` to the public internet. Limit access to localhost, VPN, or an internal operations subnet at the firewall or reverse proxy level.
5. **Protect runtime files**: `gateway-config.json`, `admin-password.txt`, `mcp-gateway-keys.txt`, and `mcp-gateway.log` contain sensitive credentials or query summaries. Keep them excluded from Git (covered by `.gitignore`) and restrict file permissions on the host (`chmod 600` on Linux).

## License

[MIT License](LICENSE)

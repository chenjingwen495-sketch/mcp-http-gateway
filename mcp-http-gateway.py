# -*- coding: utf-8 -*-
"""
MCP HTTP Gateway: aggregate local stdio MCP servers behind a single Streamable HTTP endpoint.

Features:
1. Credentials stay on the server: clients connect with "url + key" only (Authorization: Bearer
   or ?key=...). No local Python runtime, scripts, or database passwords are needed on clients.
2. Multi-backend routing: mount multiple stdio MCP servers (read-only MySQL/MongoDB backends or
   multi-tool business pools) behind one HTTP endpoint.
3. Declarative 2-level role access control (dev / biz):
   - Configure optional "roles": ["dev", "biz"] on each entry in mcpServers.
   - If omitted, standard backends default to ["dev"], and business pools (MCP_SERVER_KIND=business)
     default to ["dev", "biz"] with tool-level filtering via params._caller_role.
4. Built-in Web Admin Console (/admin): separate admin password authentication, live credential
   updates with hot backend restart, online DB connectivity checks, and API key management.
5. Zero external Python dependencies (standard library only), with 10MB log rotation.

Environment variables:
    GATEWAY_CONFIG          Backend config JSON path (default: <data_dir>/gateway-config.json)
    GATEWAY_DATA_DIR        Runtime data directory for config/keys/logs (default: script directory)
    GATEWAY_PORT            Listening port (default: 8787)
    GATEWAY_PUBLIC_URL      Public base URL shown in /guide and generated client configs
    GATEWAY_KEYS            API keys file path (default: <data_dir>/mcp-gateway-keys.txt)
    GATEWAY_LOG             Audit log file path (default: <data_dir>/mcp-gateway.log)
    GATEWAY_TIMEOUT         Per-request backend timeout in seconds (default: 90)
    GATEWAY_ADMIN_PASSWORD  Admin password file path (default: <data_dir>/admin-password.txt)
    GATEWAY_SERVER_NAME     MCP serverInfo.name & client config key (default: mcp-http-gateway)
    GATEWAY_KEY_PREFIX      Prefix for newly generated API keys (default: mcp-)
    GATEWAY_INSTRUCTIONS    Optional global MCP initialize instructions override
    GATEWAY_BIZ_WORKERS     Worker pool size for multi-tool business backends (default: 3, max: 8)

API key file format (one per line, hot-reloaded on every request):
    <key> # label | role=biz
    <key> # label | role=dev
    # Comment out a line to revoke the key immediately; omitted role defaults to dev.
"""

import html
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("GATEWAY_DATA_DIR") or BASE_DIR
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.environ.get("GATEWAY_CONFIG") or os.path.join(DATA_DIR, "gateway-config.json")
PORT = int(os.environ.get("GATEWAY_PORT", "8787"))
KEYS_PATH = os.environ.get("GATEWAY_KEYS") or os.path.join(DATA_DIR, "mcp-gateway-keys.txt")
LOG_PATH = os.environ.get("GATEWAY_LOG") or os.path.join(DATA_DIR, "mcp-gateway.log")
CALL_TIMEOUT = float(os.environ.get("GATEWAY_TIMEOUT", "90"))
ADMIN_PASSWORD_PATH = os.environ.get("GATEWAY_ADMIN_PASSWORD") or os.path.join(DATA_DIR, "admin-password.txt")
PUBLIC_URL = (os.environ.get("GATEWAY_PUBLIC_URL") or "").strip().rstrip("/")
SERVER_NAME = (os.environ.get("GATEWAY_SERVER_NAME") or "mcp-http-gateway").strip() or "mcp-http-gateway"
KEY_PREFIX = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("GATEWAY_KEY_PREFIX", "mcp-")) or "mcp-"
CUSTOM_INSTRUCTIONS = (os.environ.get("GATEWAY_INSTRUCTIONS") or "").strip()
LOG_MAX_BYTES = 10 * 1024 * 1024  # Rotate audit log to .1 above 10MB
ADMIN_SESSION_TTL = 12 * 3600     # Admin session TTL in seconds
MAX_BODY_BYTES = 2 * 1024 * 1024  # Max HTTP request body size (2MB)
MAX_LOGIN_FAIL_ENTRIES = 1024     # Cap in-memory login rate-limit table
BIZ_WORKERS = max(1, min(int(os.environ.get("GATEWAY_BIZ_WORKERS", "3")), 8))
VERSION = "1.1.0"
_STARTED_AT = time.time()

VALID_ROLES = ("dev", "biz")

_log_lock = threading.Lock()
_keys_lock = threading.Lock()
_config_lock = threading.Lock()


def _write_text_atomic(path, text):
    """Write text via temp file + os.replace to prevent partial reads."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _sanitize_label(raw):
    """Strip line breaks, '#', and '|' to avoid key-file injection."""
    cleaned = re.sub(r"[\r\n#|]+", " ", str(raw or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:64]


def _rotate_log_if_needed():
    """Rotate audit log to .1 when over limit; fall back to copy+truncate if locked."""
    try:
        if os.path.getsize(LOG_PATH) < LOG_MAX_BYTES:
            return
        os.replace(LOG_PATH, LOG_PATH + ".1")
    except OSError:
        try:
            shutil.copyfile(LOG_PATH, LOG_PATH + ".1")
            open(LOG_PATH, "w").close()
        except OSError:
            pass


def log(msg):
    with _log_lock:
        _rotate_log_if_needed()
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg + "\n")


def read_recent_logs(limit=50, keyword=""):
    """Read up to the last 256KB of LOG_PATH, optionally filter by keyword, and return newest first."""
    limit = max(1, min(int(limit), 200))
    kw = (keyword or "").strip().lower()
    with _log_lock:
        if not os.path.exists(LOG_PATH):
            return []
        try:
            with open(LOG_PATH, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                read_bytes = min(size, 256 * 1024)
                f.seek(size - read_bytes)
                raw = f.read().decode("utf-8", errors="replace")
        except OSError:
            return []
    lines = [line.rstrip("\r") for line in raw.splitlines() if line.strip()]
    # If we started mid-file, drop the likely truncated first line
    if size > 256 * 1024 and len(lines) > 1:
        lines = lines[1:]
    if kw:
        lines = [line for line in lines if kw in line.lower()]
    return list(reversed(lines[-limit:]))


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def public_base_url():
    """Return base URL for /guide and generated client configs."""
    if PUBLIC_URL:
        return PUBLIC_URL
    return "http://%s:%d" % (lan_ip(), PORT)


def _resolve_command(cmd):
    """Resolve backend command cross-platform, falling back to sys.executable for Python."""
    raw = str(cmd or "").strip()
    if raw and (os.path.exists(raw) or shutil.which(raw)):
        return raw
    if "python" in raw.lower() or not raw:
        return sys.executable
    return raw


def _resolve_script_arg(arg, config_dir):
    """Resolve relative .py script paths across config dir and BASE_DIR."""
    if not (isinstance(arg, str) and arg.endswith(".py")):
        return arg
    if os.path.isabs(arg) and os.path.exists(arg):
        return arg
    parts = [p for p in arg.replace("\\", "/").split("/") if p and p != "."]
    for root in (config_dir, BASE_DIR):
        cand = os.path.normpath(os.path.join(root, *parts))
        if os.path.exists(cand):
            return cand
    return os.path.normpath(os.path.join(BASE_DIR, *parts))


def _normalize_roles(raw_roles):
    """Normalize optional 'roles' list from gateway-config.json to a lowercase set or None."""
    if not raw_roles:
        return None
    if isinstance(raw_roles, str):
        items = [x.strip().lower() for x in raw_roles.split(",") if x.strip()]
    elif isinstance(raw_roles, (list, tuple, set)):
        items = [str(x).strip().lower() for x in raw_roles if str(x).strip()]
    else:
        return None
    valid = {r for r in items if r in VALID_ROLES}
    return valid if valid else None


def _server_allowed_for_role(server, role):
    """Check whether a role may access the given backend server."""
    if server.allowed_roles:
        return role in server.allowed_roles
    if server.is_business:
        return True
    return role == "dev"


def _effective_roles_list(server):
    """Return sorted list of effective roles for display in /guide and /admin."""
    if server.allowed_roles:
        return sorted(server.allowed_roles)
    if server.is_business:
        return ["biz", "dev"]
    return ["dev"]


def _parse_label_and_role(raw_comment, fallback_label):
    """Parse label and optional role=dev|biz from '#' comment. Omitted role defaults to dev."""
    text = (raw_comment or "").strip()
    role = "dev"
    m = re.search(r"\|\s*role\s*=\s*(dev|biz)\b", text, re.I)
    if m:
        role = m.group(1).lower()
        text = (text[:m.start()] + text[m.end():]).strip()
    return (text or fallback_label), role


def load_keys():
    """Load API keys file; auto-create an initial dev key if missing."""
    with _keys_lock:
        if not os.path.exists(KEYS_PATH):
            key = KEY_PREFIX + secrets.token_hex(8)
            content = (
                "# MCP HTTP Gateway API keys (one per line): key # label | role=biz or role=dev\n"
                "# Comment out a line to revoke immediately (no restart required); omitted role defaults to dev.\n"
                + key + " # admin-initial | role=dev\n"
            )
            _write_text_atomic(KEYS_PATH, content)
            print("[INFO] Generated initial API key file: " + KEYS_PATH)
        keys = {}
        with open(KEYS_PATH, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if "#" in line:
                    k, comment = line.split("#", 1)
                else:
                    k, comment = line, ""
                k = k.strip()
                if k:
                    label, role = _parse_label_and_role(comment, k[:12])
                    keys[k] = {"label": label, "role": role}
        return keys


# ---------- Admin console auth (isolated from external API keys) ----------

_admin_lock = threading.Lock()
_sessions = {}     # token -> expire timestamp
_login_fails = {}  # ip -> [consecutive failures, lock_until timestamp]


def load_admin_password():
    """Load admin password file; auto-generate one if missing."""
    if not os.path.exists(ADMIN_PASSWORD_PATH):
        pw = "mcp-admin-" + secrets.token_hex(8)
        content = (
            "# /admin login password (edit this line directly; takes effect immediately)\n"
            + pw + "\n"
        )
        _write_text_atomic(ADMIN_PASSWORD_PATH, content)
        print("[INFO] Generated admin password file: " + ADMIN_PASSWORD_PATH)
        print("[INFO] Admin login password: " + pw)
    with open(ADMIN_PASSWORD_PATH, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith("#"):
                return line
    return ""


def _save_admin_password(pw):
    content = "# /admin login password (edit this line directly; takes effect immediately)\n" + pw + "\n"
    _write_text_atomic(ADMIN_PASSWORD_PATH, content)


def _prune_login_fails(now):
    """Bound _login_fails memory by dropping expired entries and oldest records if still oversized."""
    if len(_login_fails) <= MAX_LOGIN_FAIL_ENTRIES:
        return
    expired = [k for k, (cnt, lock_until) in _login_fails.items() if lock_until and lock_until <= now]
    for k in expired:
        _login_fails.pop(k, None)
    if len(_login_fails) > MAX_LOGIN_FAIL_ENTRIES:
        # Remove oldest inserted entries (Python dict preserves insertion order)
        excess = len(_login_fails) - MAX_LOGIN_FAIL_ENTRIES
        for k in list(_login_fails.keys())[:excess]:
            _login_fails.pop(k, None)


def admin_login(password, ip):
    """Verify admin password and issue session token; lock IP for 60s after 5 failures."""
    with _admin_lock:
        now = time.time()
        _prune_login_fails(now)
        fails, lock_until = _login_fails.get(ip, (0, 0))
        if now < lock_until:
            return None
        real = load_admin_password()
        ok = bool(password) and bool(real) and secrets.compare_digest(
            password.encode("utf-8"), real.encode("utf-8")
        )
        if ok:
            _login_fails.pop(ip, None)
            for t in [t for t, exp in _sessions.items() if exp <= now]:
                _sessions.pop(t, None)
            token = secrets.token_hex(16)
            _sessions[token] = now + ADMIN_SESSION_TTL
            return token
        fails += 1
        _login_fails.pop(ip, None)
        _login_fails[ip] = (fails, now + 60) if fails >= 5 else (fails, 0)
        return None


def check_admin_token(token):
    """Validate X-Admin-Token session header."""
    if not token:
        return False
    with _admin_lock:
        exp = _sessions.get(token)
        if exp is None or time.time() > exp:
            _sessions.pop(token, None)
            return False
        return True


class GatewayError(Exception):
    pass


class StdioServer:
    """Manage a single stdio MCP subprocess with auto-restart and schema caching."""

    def __init__(self, name, command, args, env, tool_name, instructions, is_business=False, allowed_roles=None):
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = env
        self.tool_name = tool_name
        self.instructions = instructions
        self.is_business = is_business
        self.allowed_roles = allowed_roles
        self.lock = threading.Lock()
        self.proc = None
        self._err_fh = None
        self._tools_cache = None
        self._biz_tools_cache = None
        self._tools_schema_cache = {}  # role -> list of tool dicts

    def _ensure(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        self._kill()
        self._err_fh = open(LOG_PATH, "ab")
        self.proc = subprocess.Popen(
            [self.command] + self.args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._err_fh,
            env={**os.environ, **self.env},
        )
        log("backend %s spawned (pid=%s)" % (self.name, self.proc.pid))

    def _kill(self):
        self._tools_cache = None
        self._biz_tools_cache = None
        self._tools_schema_cache = {}
        proc = self.proc
        self.proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        if self._err_fh is not None:
            try:
                self._err_fh.close()
            except Exception:
                pass
            self._err_fh = None

    def restart(self):
        """Stop subprocess and clear caches under lock; next request restarts it."""
        with self.lock:
            self._kill()

    def update_env(self, env):
        """Replace env and stop subprocess so the next request picks up new credentials."""
        with self.lock:
            self.env = env
            self._kill()

    def call(self, request_obj):
        line = json.dumps(request_obj, ensure_ascii=True)
        with self.lock:
            self._ensure()
            try:
                self.proc.stdin.write((line + "\n").encode("ascii"))
                self.proc.stdin.flush()
            except Exception as exc:
                self._kill()
                raise GatewayError("backend %s stdin broken: %s" % (self.name, exc))
            box = {}

            def reader():
                box["line"] = self.proc.stdout.readline()

            t = threading.Thread(target=reader, daemon=True)
            t.start()
            t.join(CALL_TIMEOUT)
            if "line" not in box or not box["line"].strip():
                self._kill()
                raise GatewayError(
                    "backend %s no response within %.0fs (timeout or crash)" % (self.name, CALL_TIMEOUT)
                )
            try:
                return json.loads(box["line"])
            except Exception as exc:
                self._kill()
                raise GatewayError("backend %s bad response: %s" % (self.name, exc))

    def list_tools(self, role="dev"):
        """Fetch tools list (cached in memory). Business backends receive _caller_role."""
        cache_key = role if self.is_business else "dev"
        cached = self._tools_schema_cache.get(cache_key)
        if cached is not None:
            return cached, None
        req = {"jsonrpc": "2.0", "id": 0, "method": "tools/list"}
        if self.is_business:
            req["params"] = {"_caller_role": role}
        resp = self.call(req)
        if "result" not in resp:
            return None, resp
        tools = (resp.get("result") or {}).get("tools") or []
        self._tools_schema_cache[cache_key] = tools
        if cache_key == "dev":
            self._tools_cache = {t.get("name") for t in tools if t.get("name")}
        elif cache_key == "biz" and self.is_business:
            self._biz_tools_cache = {t.get("name") for t in tools if t.get("name")}
        return tools, None

    def tool_names(self):
        """Return set of tool names exposed by this backend."""
        if self._tools_cache is not None:
            return self._tools_cache
        tools, err = self.list_tools(role="dev")
        if err is not None:
            return {self.tool_name}
        self._tools_cache = {t.get("name") for t in (tools or []) if t.get("name")}
        return self._tools_cache

    def biz_tool_names(self):
        """Return set of tool names allowed for 'biz' role on business backends."""
        if not self.is_business:
            return set()
        if self._biz_tools_cache is not None:
            return self._biz_tools_cache
        tools, err = self.list_tools(role="biz")
        if err is not None:
            return set()
        self._biz_tools_cache = {t.get("name") for t in (tools or []) if t.get("name")}
        return self._biz_tools_cache

    def status_info(self):
        alive = self.proc is not None and self.proc.poll() is None
        state = "running" if alive else ("idle" if self.proc is None else "dead")
        return {
            "name": self.name,
            "tool": self.tool_name,
            "type": _backend_type(self.env) or "other",
            "roles": _effective_roles_list(self),
            "state": state,
            "pid": self.proc.pid if alive else None,
        }


class BusinessWorkerPool:
    """Process pool for multi-tool business stdio backends to enable concurrent calls."""

    def __init__(self, name, command, args, env, tool_name, instructions, size=BIZ_WORKERS, allowed_roles=None):
        self.name = name
        self.command = command
        self.args = list(args)
        self.env = env
        self.tool_name = tool_name
        self.instructions = instructions
        self.is_business = True
        self.allowed_roles = allowed_roles
        self.workers = [
            StdioServer(
                name=f"{name}-w{i+1}",
                command=command,
                args=args,
                env=env,
                tool_name=tool_name,
                instructions=instructions,
                is_business=True,
                allowed_roles=allowed_roles,
            )
            for i in range(max(1, size))
        ]
        self._rr_lock = threading.Lock()
        self._rr_idx = 0
        self._cache_lock = threading.Lock()
        self._tools_schema_cache = {}
        self._meta_cache = {}  # (method, role) -> result for resources/list & prompts/list
        self._tools_cache = None
        self._biz_tools_cache = None

    def _pick_worker(self):
        with self._rr_lock:
            n = len(self.workers)
            alive_idle = [w for w in self.workers if w.proc is not None and w.proc.poll() is None and not w.lock.locked()]
            if alive_idle:
                return alive_idle[0]
            idle = [w for w in self.workers if not w.lock.locked()]
            if idle:
                return idle[0]
            w = self.workers[self._rr_idx % n]
            self._rr_idx += 1
            return w

    def call(self, request_obj):
        return self._pick_worker().call(request_obj)

    def list_tools(self, role="dev"):
        cache_key = "biz" if role == "biz" else "dev"
        with self._cache_lock:
            cached = self._tools_schema_cache.get(cache_key)
            if cached is not None:
                return cached, None
        req = {"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {"_caller_role": cache_key}}
        resp = self.call(req)
        if "result" not in resp:
            return None, resp
        tools = (resp.get("result") or {}).get("tools") or []
        with self._cache_lock:
            self._tools_schema_cache[cache_key] = tools
            if cache_key == "dev":
                self._tools_cache = {t.get("name") for t in tools if t.get("name")}
            else:
                self._biz_tools_cache = {t.get("name") for t in tools if t.get("name")}
        return tools, None

    def tool_names(self):
        if self._tools_cache is not None:
            return self._tools_cache
        tools, err = self.list_tools(role="dev")
        if err is not None:
            return set()
        return self._tools_cache or set()

    def biz_tool_names(self):
        if self._biz_tools_cache is not None:
            return self._biz_tools_cache
        tools, err = self.list_tools(role="biz")
        if err is not None:
            return set()
        return self._biz_tools_cache or set()

    def _clear_cache(self):
        with self._cache_lock:
            self._tools_schema_cache = {}
            self._meta_cache = {}
            self._tools_cache = None
            self._biz_tools_cache = None

    def cached_meta_call(self, msg, role):
        """Cache resources/list and prompts/list in memory to reduce handshake IPC."""
        method = msg.get("method")
        rk = "biz" if role == "biz" else "dev"
        ck = (method, rk)
        with self._cache_lock:
            hit = self._meta_cache.get(ck)
        if hit is not None:
            return {"jsonrpc": "2.0", "id": msg.get("id"), "result": hit}
        resp = self.call(_with_role(msg, role))
        if "result" in resp:
            with self._cache_lock:
                self._meta_cache[ck] = resp["result"]
        return resp

    def _kill(self):
        self._clear_cache()
        for w in self.workers:
            w._kill()

    def restart(self):
        self._clear_cache()
        for w in self.workers:
            w.restart()

    def update_env(self, env):
        self.env = env
        self._clear_cache()
        for w in self.workers:
            w.update_env(env)

    def warmup(self):
        """Warm up tool schema caches in background."""
        try:
            self.list_tools(role="dev")
            self.list_tools(role="biz")
        except Exception as exc:
            log("warmup business pool failed: %s" % exc)

    def status_info(self):
        alive_pids = [w.proc.pid for w in self.workers if w.proc is not None and w.proc.poll() is None]
        any_started = any(w.proc is not None for w in self.workers)
        state = "running" if alive_pids else ("dead" if any_started else "idle")
        if self._tools_cache is not None:
            desc = "%d tools, workers %d/%d online" % (len(self._tools_cache), len(alive_pids), len(self.workers))
        else:
            desc = "multi-tool pool (workers %d/%d online)" % (len(alive_pids), len(self.workers))
        return {
            "name": self.name,
            "tool": desc,
            "type": "business",
            "roles": _effective_roles_list(self),
            "state": state,
            "pid": alive_pids[0] if alive_pids else None,
        }


# ---------- Load configured backends ----------
if not os.path.exists(CONFIG_PATH):
    example_path = os.path.join(BASE_DIR, "gateway-config.example.json")
    print("[ERROR] Config file not found: " + CONFIG_PATH)
    print("[HINT] Copy gateway-config.example.json to %s and update your read-only DB credentials." % CONFIG_PATH)
    if os.path.exists(example_path):
        print("       Example template: " + example_path)
    sys.exit(1)

servers = []
with open(CONFIG_PATH, encoding="utf-8") as f:
    _cfg = json.load(f)
_config_dir = os.path.dirname(os.path.abspath(CONFIG_PATH))
for _name, _svc in (_cfg.get("mcpServers") or {}).items():
    _env = dict(_svc.get("env") or {})
    _cmd = _resolve_command(_svc.get("command"))
    _args = [_resolve_script_arg(_a, _config_dir) for _a in (_svc.get("args") or [])]
    _is_biz = _env.get("MCP_SERVER_KIND") == "business"
    _allowed_roles = _normalize_roles(_svc.get("roles"))
    if _is_biz:
        _env["GATEWAY_CONFIG"] = os.path.abspath(CONFIG_PATH)
    elif _env.get("GATEWAY_CONFIG") and not os.path.isabs(_env["GATEWAY_CONFIG"]):
        _env["GATEWAY_CONFIG"] = os.path.normpath(os.path.join(_config_dir, _env["GATEWAY_CONFIG"]))
    if _is_biz:
        servers.append(
            BusinessWorkerPool(
                name=_name,
                command=_cmd,
                args=_args,
                env=_env,
                tool_name=_env.get("MCP_TOOL_NAME", _name),
                instructions=_env.get("MCP_INSTRUCTIONS", ""),
                size=BIZ_WORKERS,
                allowed_roles=_allowed_roles,
            )
        )
    else:
        servers.append(
            StdioServer(
                name=_name,
                command=_cmd,
                args=_args,
                env=_env,
                tool_name=_env.get("MCP_TOOL_NAME", _name),
                instructions=_env.get("MCP_INSTRUCTIONS", ""),
                is_business=False,
                allowed_roles=_allowed_roles,
            )
        )
if not servers:
    print("[ERROR] No mcpServers configured in: " + CONFIG_PATH)
    sys.exit(1)


def _business_server():
    return next((s for s in servers if s.is_business), None)


# ---------- Admin console: config I/O and DB connectivity checks ----------

CREDENTIAL_FIELDS = {
    "mysql": ["MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASS", "MYSQL_DB"],
    "postgres": ["PG_HOST", "PG_PORT", "PG_USER", "PG_PASS", "PG_DB", "PG_SSLMODE"],
    "mongo": ["MONGO_HOST", "MONGO_PORT", "MONGO_USER", "MONGO_PASS", "MONGO_DB", "MONGO_AUTH_SOURCE"],
}
OPTIONAL_CREDENTIAL_FIELDS = {"PG_SSLMODE", "MONGO_AUTH_SOURCE"}
_KEY_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_-]{7,127})\b")


def _backend_type(env):
    if "MYSQL_HOST" in env:
        return "mysql"
    if "PG_HOST" in env:
        return "postgres"
    if "MONGO_HOST" in env:
        return "mongo"
    return None


def read_config_file():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def write_config_file(cfg):
    """Backup to .bak, then atomically replace CONFIG_PATH."""
    try:
        shutil.copyfile(CONFIG_PATH, CONFIG_PATH + ".bak")
    except OSError:
        pass
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def list_keys_detail():
    """Parse API key file and return [{'key','label','role','revoked'}], including revoked keys."""
    if not os.path.exists(KEYS_PATH):
        load_keys()
    out, seen = [], set()
    with _keys_lock:
        with open(KEYS_PATH, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                revoked = line.startswith("#")
                if revoked:
                    line = line.lstrip("#").strip()
                m = _KEY_RE.match(line)
                if not m or m.group(1) in seen:
                    continue
                key = m.group(1)
                rest = line[m.end():].strip()
                # Skip plain comment lines (must either be active or contain '#' metadata separator)
                if revoked and "#" not in rest:
                    continue
                seen.add(key)
                comment = rest[1:].strip() if rest.startswith("#") else ""
                label, role = _parse_label_and_role(comment, key[:12])
                out.append({"key": key, "label": label, "role": role, "revoked": revoked})
    return out


def _query_param(query, name):
    parsed = parse_qs(query or "", keep_blank_values=False)
    vals = parsed.get(name)
    return vals[0] if vals else None


def run_connection_check(env):
    """Run scripts/check-db-connection.py in a subprocess so the gateway stays dependency-free."""
    script = os.path.join(BASE_DIR, "scripts", "check-db-connection.py")
    try:
        proc = subprocess.run(
            [sys.executable, "-u", script],
            env={**os.environ, **env},
            capture_output=True,
            timeout=15,
        )
        out = (proc.stdout or b"").decode("utf-8", "replace")
        for line in reversed(out.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                return json.loads(line)
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return {"ok": False, "error": err[:500] or "Check script returned no output"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Connection check timed out (15s)"}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def _rpc_result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _with_role(msg, role):
    """Copy JSON-RPC request and attach params._caller_role (forwarded to business backends only)."""
    copied = dict(msg)
    params = dict(copied.get("params") or {})
    params["_caller_role"] = role
    copied["params"] = params
    return copied


def _find_target_server(tool_name):
    """Locate the backend owning tool_name (single-tool match first, then multi-tool scan)."""
    for s in servers:
        if not s.is_business and s.tool_name == tool_name:
            return s
    biz = _business_server()
    if biz is not None:
        if biz._tools_cache is not None and tool_name in biz._tools_cache:
            return biz
        if tool_name in biz.tool_names():
            return biz
    for s in servers:
        if s is not biz and tool_name in s.tool_names():
            return s
    return None


def _build_instructions(role):
    """Build initialize instructions dynamically from permitted backends or GATEWAY_INSTRUCTIONS."""
    if CUSTOM_INSTRUCTIONS:
        return CUSTOM_INSTRUCTIONS
    lines = ["%s (read-only MCP HTTP gateway, role=%s)." % (SERVER_NAME, role)]
    for s in servers:
        if not _server_allowed_for_role(s, role):
            continue
        label = s.name if s.is_business else s.tool_name
        inst = (s.instructions or "").strip()
        if inst:
            lines.append("- %s: %s" % (label, inst))
        else:
            lines.append("- %s (%s)" % (label, s.name))
    return "\n".join(lines)


def _render_guide_html():
    esc_name = html.escape(SERVER_NAME)
    esc_ver = html.escape(VERSION)
    esc_url = html.escape(public_base_url())
    rows = []
    for s in servers:
        btype = "business" if s.is_business else (_backend_type(s.env) or "stdio")
        role_tags = "".join(
            '<span class="tag %s">%s</span>' % (html.escape(r), html.escape(r))
            for r in _effective_roles_list(s)
        )
        tool_label = "multi-tool pool" if s.is_business else html.escape(s.tool_name)
        rows.append(
            "<tr><td><code>%s</code></td><td><code>%s</code></td><td>%s</td><td>%s</td></tr>"
            % (html.escape(s.name), tool_label, html.escape(btype), role_tags)
        )
    table_rows = "\n".join(rows) if rows else '<tr><td colspan="4" class="muted">No backends configured</td></tr>'
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>""" + esc_name + """ - Service Guide</title>
<style>
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#f3f4f6;color:#111827;line-height:1.6}
.wrap{max-width:960px;margin:24px auto;padding:0 16px}
.card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px 22px;margin-bottom:14px}
h1{font-size:21px;margin:0 0 6px} h2{font-size:16px;margin:0 0 10px}
.muted{color:#6b7280;font-size:13px}
.tag{display:inline-block;padding:2px 8px;border-radius:999px;font-size:12px;margin-right:6px}
.biz{background:#dbeafe;color:#1d4ed8} .dev{background:#fef3c7;color:#b45309}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:7px 8px;border-bottom:1px solid #e5e7eb}
pre{background:#111827;color:#f9fafb;padding:12px 14px;border-radius:8px;overflow:auto;font-size:12px}
</style></head><body><div class="wrap">
<div class="card"><h1>""" + esc_name + """ <span class="muted">v""" + esc_ver + """</span></h1>
<p class="muted">Zero-dependency Streamable HTTP gateway for stdio MCP servers · Credentials stay server-side · Role-based access control</p></div>
<div class="card"><h2>1. Client Configuration</h2>
<p class="muted">Recommended: pass your API key via the <code>Authorization: Bearer</code> header.</p>
<pre>{
  "mcpServers": {
    \"""" + esc_name + """\": {
      "url": \"""" + esc_url + """/mcp\",
      "headers": {
        "Authorization": "Bearer &lt;YOUR_API_KEY&gt;"
      }
    }
  }
}</pre>
<p class="muted">Alternative (for clients that do not support custom headers):</p>
<pre>{
  "mcpServers": {
    \"""" + esc_name + """\": {
      "url": \"""" + esc_url + """/mcp?key=&lt;YOUR_API_KEY&gt;\"
    }
  }
}</pre></div>
<div class="card"><h2>2. Configured Backends</h2><table>
<tr><th>Backend</th><th>Tool</th><th>Type</th><th>Allowed Roles</th></tr>
""" + table_rows + """
</table></div>
<div class="card"><h2>3. Endpoints</h2>
<p class="muted"><code>POST /mcp</code> MCP JSON-RPC endpoint · <code>GET /health</code> Health check · <code>GET /guide</code> This page · <code>GET /admin</code> Admin console</p>
</div></div></body></html>"""


def dispatch(msg, label, role="dev"):
    """Handle a single JSON-RPC message. Returns (http_status, response_obj or None)."""
    method = msg.get("method")
    mid = msg.get("id")
    role = role if role in VALID_ROLES else "dev"

    # Notifications (no id): swallow without forwarding to stdio backends
    if "id" not in msg:
        return (202, None)

    biz = _business_server()

    if method == "initialize":
        params = msg.get("params") or {}
        result = {
            "protocolVersion": params.get("protocolVersion", "2025-03-26"),
            "capabilities": {
                "tools": {"listChanged": False},
                "resources": {"listChanged": False},
                "prompts": {"listChanged": False},
            },
            "serverInfo": {"name": SERVER_NAME, "version": VERSION},
            "instructions": _build_instructions(role),
        }
        return (200, _rpc_result(mid, result))

    if method == "ping":
        return (200, _rpc_result(mid, {}))

    if method == "tools/list":
        tools = []
        ordered = ([biz] if biz else []) + [s for s in servers if s is not biz]
        for s in ordered:
            if not _server_allowed_for_role(s, role):
                continue
            sub_tools, err = s.list_tools(role=role)
            if err is not None:
                return (200, err)
            tools.extend(sub_tools or [])
        return (200, _rpc_result(mid, {"tools": tools}))

    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        target = _find_target_server(name)
        if target is None:
            return (200, _rpc_error(mid, -32602, "Unknown tool: %r" % name))
        if not _server_allowed_for_role(target, role):
            return (200, _rpc_error(mid, -32001, "Permission denied for role %r: tool %r is not allowed" % (role, name)))
        if target.is_business and role == "biz":
            allowed = target.biz_tool_names()
            if name not in allowed:
                return (200, _rpc_error(mid, -32001, "Permission denied for role 'biz': tool %r requires role 'dev'" % name))
        out_msg = _with_role(msg, role) if target.is_business else msg
        return (200, target.call(out_msg))

    if method in ("resources/list", "resources/read", "prompts/list", "prompts/get"):
        if biz is None or not _server_allowed_for_role(biz, role):
            if method == "resources/list":
                return (200, _rpc_result(mid, {"resources": []}))
            if method == "prompts/list":
                return (200, _rpc_result(mid, {"prompts": []}))
            return (200, _rpc_error(mid, -32601, "Resource/prompt backend not available for this role"))
        if method in ("resources/list", "prompts/list") and hasattr(biz, "cached_meta_call"):
            return (200, biz.cached_meta_call(msg, role))
        return (200, biz.call(_with_role(msg, role)))

    if method == "resources/templates/list":
        return (200, _rpc_result(mid, {"resourceTemplates": []}))

    return (200, _rpc_error(mid, -32601, "Unsupported method: %s" % method))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=True).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_raw(self, status, text=b""):
        self.send_response(status)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        if text:
            self.wfile.write(text)

    def _extract_key(self):
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        query = self.path.split("?", 1)
        if len(query) == 2:
            return _query_param(query[1], "key")
        return None

    # ---------- Admin console ----------

    def _serve_admin_page(self):
        try:
            with open(os.path.join(BASE_DIR, "admin.html"), "rb") as f:
                body = f.read()
        except OSError:
            self._send_raw(500, b"admin.html not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _check_admin(self):
        """Require X-Admin-Token session; external API keys are always rejected."""
        if check_admin_token(self.headers.get("X-Admin-Token")):
            return True
        self._send_json(401, {"error": "unauthorized"})
        log("ADMIN 401 %s from %s" % (self.path.split("?", 1)[0], self.client_address[0]))
        return False

    def _read_json(self):
        """Read JSON body up to MAX_BODY_BYTES. Returns (obj, err_sent)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None, True
        if length < 0:
            self._send_json(400, {"error": "invalid Content-Length"})
            return None, True
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"error": "payload too large"})
            return None, True
        try:
            body = self.rfile.read(length) if length else b""
            return json.loads(body), False
        except Exception as exc:
            self._send_json(400, {"error": "bad request: %s" % exc})
            return None, True

    def _admin_api_get(self, path, query):
        if not self._check_admin():
            return
        if path == "/admin/api/status":
            backends = [s.status_info() for s in servers]
            self._send_json(200, {
                "version": VERSION,
                "server_name": SERVER_NAME,
                "uptime_seconds": int(time.time() - _STARTED_AT),
                "backends": backends,
            })
        elif path == "/admin/api/config":
            out = []
            for name, svc in (read_config_file().get("mcpServers") or {}).items():
                env = svc.get("env") or {}
                is_biz = env.get("MCP_SERVER_KIND") == "business"
                btype = "business" if is_biz else _backend_type(env)
                fields = {}
                if btype in CREDENTIAL_FIELDS:
                    for k in CREDENTIAL_FIELDS[btype]:
                        # Never return stored passwords (empty string means keep unchanged)
                        fields[k] = "" if k.endswith("_PASS") else env.get(k, "")
                out.append({
                    "name": name,
                    "type": btype or "other",
                    "tool": "multi-tool pool" if is_biz else env.get("MCP_TOOL_NAME", name),
                    "fields": fields,
                })
            self._send_json(200, {"backends": out})
        elif path == "/admin/api/keys":
            self._send_json(200, {"keys": list_keys_detail()})
        elif path == "/admin/api/logs":
            raw_limit = _query_param(query, "limit")
            try:
                limit = int(raw_limit) if raw_limit else 50
            except ValueError:
                limit = 50
            keyword = _query_param(query, "q") or ""
            lines = read_recent_logs(limit=limit, keyword=keyword)
            self._send_json(200, {
                "lines": lines,
                "count": len(lines),
                "log_file": os.path.basename(LOG_PATH),
            })
        elif path == "/admin/api/client-config":
            key = _query_param(query, "key")
            if key not in load_keys():
                self._send_json(404, {"error": "API key does not exist or has been revoked"})
                return
            cfg = {
                "mcpServers": {
                    SERVER_NAME: {
                        "url": "%s/mcp" % public_base_url(),
                        "headers": {"Authorization": "Bearer %s" % key},
                    }
                }
            }
            self._send_json(200, cfg)
        else:
            self._send_raw(404, b"not found")

    def _admin_api_post(self, path):
        ip = self.client_address[0]
        if path == "/admin/api/login":
            obj, err = self._read_json()
            if err:
                return
            token = admin_login(str((obj or {}).get("password") or ""), ip)
            if token is None:
                self._send_json(401, {"error": "Invalid password or temporarily locked"})
                log("ADMIN login fail from %s" % ip)
                return
            log("ADMIN login ok from %s" % ip)
            self._send_json(200, {"token": token})
            return
        if not self._check_admin():
            return
        obj, err = self._read_json()
        if err:
            return
        obj = obj or {}
        if path == "/admin/api/config":
            self._admin_save_config(obj, ip)
        elif path == "/admin/api/test":
            self._admin_test_connection(obj, ip)
        elif path == "/admin/api/keys":
            self._admin_add_key(obj, ip)
        elif path == "/admin/api/keys/revoke":
            self._admin_revoke_key(obj, ip)
        elif path == "/admin/api/password":
            self._admin_change_password(obj, ip)
        else:
            self._send_raw(404, b"not found")

    def _admin_save_config(self, obj, ip):
        name = obj.get("name")
        with _config_lock:
            cfg = read_config_file()
            svc = (cfg.get("mcpServers") or {}).get(name)
            if svc is None:
                self._send_json(404, {"error": "unknown backend: %r" % name})
                return
            env = svc.get("env") or {}
            btype = _backend_type(env)
            if not btype:
                self._send_json(400, {"error": "This backend does not support DB credential editing"})
                return
            fields = obj.get("fields") or {}
            for k in CREDENTIAL_FIELDS[btype]:
                if k not in fields:
                    continue
                v = str(fields[k]).strip()
                if not v:
                    if k.endswith("_PASS"):
                        continue
                    if k in OPTIONAL_CREDENTIAL_FIELDS:
                        env[k] = ""
                        continue
                    self._send_json(400, {"error": "%s cannot be empty" % k})
                    return
                if k.endswith("_PORT") and not v.isdigit():
                    self._send_json(400, {"error": "%s must be numeric" % k})
                    return
                env[k] = v
            svc["env"] = env
            write_config_file(cfg)
        target = next((s for s in servers if s.name == name), None)
        if target is not None:
            target.update_env(env)
        for s in servers:
            if s.is_business:
                s.restart()
        log("ADMIN config saved backend=%s from %s" % (name, ip))
        self._send_json(200, {"ok": True})

    def _admin_test_connection(self, obj, ip):
        name = obj.get("name")
        cfg = read_config_file()
        svc = (cfg.get("mcpServers") or {}).get(name)
        if svc is None:
            self._send_json(404, {"error": "unknown backend: %r" % name})
            return
        env = dict(svc.get("env") or {})
        btype = _backend_type(env)
        if not btype:
            self._send_json(400, {"error": "This backend does not support DB connection tests"})
            return
        for k in CREDENTIAL_FIELDS[btype]:
            v = str((obj.get("fields") or {}).get(k, "")).strip()
            if v:
                env[k] = v
        sub = {k: env.get(k, "") for k in CREDENTIAL_FIELDS[btype]}
        sub["CHECK_TYPE"] = btype
        result = run_connection_check(sub)
        log("ADMIN test backend=%s ok=%s from %s" % (name, result.get("ok"), ip))
        self._send_json(200, result)

    def _admin_add_key(self, obj, ip):
        label = _sanitize_label(obj.get("label"))
        if not label:
            self._send_json(400, {"error": "Please provide a valid label"})
            return
        role = str(obj.get("role") or "biz").strip().lower()
        if role not in VALID_ROLES:
            self._send_json(400, {"error": "Role must be biz or dev"})
            return
        if not os.path.exists(KEYS_PATH):
            load_keys()
        key = KEY_PREFIX + secrets.token_hex(8)
        with _keys_lock:
            existing = ""
            if os.path.exists(KEYS_PATH):
                with open(KEYS_PATH, encoding="utf-8") as f:
                    existing = f.read()
            if existing and not existing.endswith("\n"):
                existing += "\n"
            existing += "%s # %s | role=%s\n" % (key, label, role)
            _write_text_atomic(KEYS_PATH, existing)
        log("ADMIN key added label=%r role=%s from %s" % (label, role, ip))
        self._send_json(200, {"key": key, "label": label, "role": role})

    def _admin_revoke_key(self, obj, ip):
        key = str(obj.get("key") or "").strip()
        if not _KEY_RE.match(key):
            self._send_json(400, {"error": "invalid key"})
            return
        hit = False
        with _keys_lock:
            lines = []
            with open(KEYS_PATH, encoding="utf-8") as f:
                for raw in f:
                    stripped = raw.strip()
                    if stripped and not stripped.startswith("#") and stripped.split("#", 1)[0].strip() == key:
                        hit = True
                        lines.append("# " + raw.rstrip("\r\n") + "\n")
                        continue
                    lines.append(raw)
            if not hit:
                self._send_json(404, {"error": "key not found or already revoked"})
                return
            _write_text_atomic(KEYS_PATH, "".join(lines))
        log("ADMIN key revoked key=%s... from %s" % (key[:12], ip))
        self._send_json(200, {"ok": True})

    def _admin_change_password(self, obj, ip):
        current = str(obj.get("current") or "")
        new = str(obj.get("new") or "")
        real = load_admin_password()
        if not real or not secrets.compare_digest(current.encode("utf-8"), real.encode("utf-8")):
            self._send_json(401, {"error": "Current password is incorrect"})
            return
        if len(new) < 8:
            self._send_json(400, {"error": "New password must be at least 8 characters"})
            return
        _save_admin_password(new)
        cur_token = self.headers.get("X-Admin-Token")
        with _admin_lock:
            keep_exp = _sessions.get(cur_token)
            _sessions.clear()
            if cur_token and keep_exp and time.time() <= keep_exp:
                _sessions[cur_token] = keep_exp
        log("ADMIN password changed from %s" % ip)
        self._send_json(200, {"ok": True})

    def _serve_guide_page(self):
        body = _render_guide_html().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parts = self.path.split("?", 1)
        path = parts[0]
        query = parts[1] if len(parts) == 2 else ""
        if path == "/health":
            self._send_raw(200, b"ok")
        elif path in ("/", "/guide", "/guide/"):
            self._serve_guide_page()
        elif path in ("/admin", "/admin/"):
            self._serve_admin_page()
        elif path.startswith("/admin/api/"):
            self._admin_api_get(path, query)
        else:
            log("GET %s -> 405 (no SSE stream; streamable-http only) from %s" % (path, self.client_address[0]))
            self._send_raw(405, b"method not allowed")

    def do_DELETE(self):
        log("DELETE %s -> 405 from %s" % (self.path, self.client_address[0]))
        self._send_raw(405, b"method not allowed")

    def do_PUT(self):
        log("PUT %s -> 405 from %s" % (self.path, self.client_address[0]))
        self._send_raw(405, b"method not allowed")

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path.startswith("/admin/api/"):
            self._admin_api_post(path)
            return
        if path not in ("/mcp", "/"):
            self._send_raw(404, b"not found")
            return

        client_ip = self.client_address[0]
        key = self._extract_key()
        keys = load_keys()
        entry = keys.get(key) if key else None
        if entry is None:
            self._send_json(401, {"error": "invalid or missing key"})
            log("401 key=%s from %s %s" % ("present" if key else "missing", client_ip, path))
            return
        label = entry["label"]
        role = entry["role"]

        msg, err = self._read_json()
        if err:
            return

        started = time.time()
        try:
            if isinstance(msg, list):
                outs = []
                batch_items = []
                for m in msg:
                    _, resp = dispatch(m, label, role=role)
                    if resp is not None:
                        outs.append(resp)
                    if isinstance(m, dict):
                        batch_items.append(self._summarize(m) or str(m.get("method") or "?"))
                if outs:
                    self._send_json(200, outs)
                else:
                    self._send_raw(202)
                summary = "batch x%d [%s]" % (len(msg), ", ".join(batch_items)[:200])
            else:
                status, resp = dispatch(msg, label, role=role)
                if resp is None:
                    self._send_raw(202)
                else:
                    self._send_json(status, resp)
                summary = self._summarize(msg)
        except GatewayError as exc:
            self._send_json(200, _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32000, str(exc)))
            summary = "gateway-error: %s" % exc
        except Exception as exc:
            self._send_json(200, _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32603, str(exc)))
            summary = "error: %s" % exc

        elapsed = int((time.time() - started) * 1000)
        method_tag = "batch" if isinstance(msg, list) else (msg.get("method") if isinstance(msg, dict) else "?")
        log("%s(%s) %-14s %s (%d ms) from %s" % (label, role, method_tag, summary, elapsed, client_ip))

    @staticmethod
    def _summarize(msg):
        method = msg.get("method")
        if method == "tools/call":
            params = msg.get("params") or {}
            args = params.get("arguments") or {}
            if "sql" in args:
                return (params.get("name") or "?") + " " + re.sub(r"\s+", " ", str(args["sql"]))[:300]
            if "operation" in args:
                return (params.get("name") or "?") + " " + str(args.get("operation")) + " " + str(args.get("collection") or "")
            return (params.get("name") or "?") + " " + json.dumps(args, ensure_ascii=False)[:180]
        if method in ("resources/read", "prompts/get"):
            params = msg.get("params") or {}
            return str(params.get("uri") or params.get("name") or "")
        return ""

    def log_message(self, fmt, *args):
        pass


def _safe_client_filename(label, key, used):
    """Build collision-free client config filename."""
    is_ascii_slug = bool(re.match(r"^[0-9A-Za-z_-]+$", label or ""))
    if is_ascii_slug:
        name = "client-config-%s.json" % label
        if name not in used:
            used.add(name)
            return name
    slug = re.sub(r"[^0-9A-Za-z_-]+", "_", label or "").strip("_") or "client"
    name = "client-config-%s-%s.json" % (slug, key[-6:])
    used.add(name)
    return name


def write_client_configs(keys):
    base = public_base_url()
    used = set()
    for key, info in keys.items():
        label = info["label"]
        fname = _safe_client_filename(label, key, used)
        path = os.path.join(DATA_DIR, fname)
        cfg = {
            "mcpServers": {
                SERVER_NAME: {
                    "url": "%s/mcp" % base,
                    "headers": {"Authorization": "Bearer %s" % key},
                }
            }
        }
        _write_text_atomic(path, json.dumps(cfg, ensure_ascii=False, indent=2))
        print("[INFO] Client config written: %s (role=%s)" % (path, info["role"]))


def main():
    keys = load_keys()
    load_admin_password()
    pub = public_base_url()
    print("=" * 60)
    print(" %s v%s" % (SERVER_NAME, VERSION))
    print(" App dir: %s | Data dir: %s" % (BASE_DIR, DATA_DIR))
    print(" Config:  %s" % CONFIG_PATH)
    print(" Backends: %s" % ", ".join(
        "%s(%s)" % (s.name, "business" if s.is_business else s.tool_name) for s in servers
    ))
    print(" Listen:  http://0.0.0.0:%d/mcp  (/health, /guide, /admin)" % PORT)
    print(" Public:  %s/mcp" % pub)
    print(" Admin:   %s/admin  (password file: %s)" % (pub, ADMIN_PASSWORD_PATH))
    print(" Keys:    %s  (%d active)" % (KEYS_PATH, len(keys)))
    print(" Log:     %s" % LOG_PATH)
    print(" Stop:    Ctrl+C")
    print("=" * 60)
    write_client_configs(keys)
    biz = _business_server()
    if biz is not None and hasattr(biz, "warmup"):
        threading.Thread(target=biz.warmup, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[INFO] Gateway stopped")


if __name__ == "__main__":
    main()

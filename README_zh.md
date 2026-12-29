# mcp-http-gateway

[English](README.md) | **简体中文**

一个**零外部依赖**（网关核心仅使用 Python 标准库）的 **Streamable HTTP 网关**，用于将本地 stdio [MCP (Model Context Protocol)](https://modelcontextprotocol.io/) 服务聚合暴露为统一的远程 HTTP 端点，内置**只读 MySQL & MongoDB MCP 后端**、**角色分权**与**单文件 Web 管理后台**。

> 数据库凭证只留在服务端：AI 客户端仅需「URL + API Key」即可接入，无需在客户端安装 Python、分发脚本或暴露任何数据库密码。

## 核心特性

- **网关零依赖**：`mcp-http-gateway.py` 仅使用 Python 标准库（`http.server`、`subprocess`、`threading`、`json`）。
- **凭证不出本机**：调用方拿不到数据库账号密码与查询脚本，密钥可随时在服务端热吊销。
- **内置只读数据库后端**：
  - `scripts/mcp-mysql-readonly.py`：仅允许 `SELECT` / `WITH` / `SHOW` / `EXPLAIN` / `DESCRIBE`，拦截 `INTO OUTFILE`/`DUMPFILE` 与多语句注入，支持单次返回行数截断与动态表清单发现。
  - `scripts/mcp-mongodb-readonly.py`：仅支持 `find` / `count` / `distinct` / `list_collections`，带服务端超时（`maxTimeMS`）、条数上限与动态集合清单发现。
- **声明式 2 级角色分权（`dev` / `biz`）**：通过 `gateway-config.json` 中每个后端的 `"roles": ["dev", "biz"]` 精确控制可见范围；对多工具后端（`MCP_SERVER_KIND=business`）自动透传 `params._caller_role`，便于后端实现工具级权限与脱敏。
- **内置 Web 管理台（`/admin`）**：独立管理密码登录（与对外 Key 完全隔离），支持数据库凭证在线编辑与热重启后端（网关进程不中断）、在线测试连接、API Key 分角色增删吊销（热生效）及导出客户端配置。
- **审计日志自动轮转**：`mcp-gateway.log` 超过 10 MB 自动轮转为 `.1`。
- **开箱即用 Docker 部署**：提供 `Dockerfile` 与 `docker-compose.yml`，运行时数据持久化在 `./data`。

## 架构概览

```mermaid
flowchart LR
    C1["MCP 客户端 (role=dev)"] -- "POST /mcp<br/>Bearer key / ?key=" --> GW
    C2["MCP 客户端 (role=biz)"] -- "POST /mcp<br/>Bearer key / ?key=" --> GW
    Admin["运维浏览器"] -- "GET /admin<br/>X-Admin-Token" --> GW

    GW["mcp-http-gateway.py<br/>(HTTP :8787, 零依赖)"]

    GW -- "stdio" --> MY["mcp-mysql-readonly.py"]
    GW -- "stdio" --> MG["mcp-mongodb-readonly.py"]
    GW -- "stdio 并发池" --> CUSTOM["自定义 stdio MCP 后端"]

    MY --> MyDB[("MySQL（只读账号）")]
    MG --> MgDB[("MongoDB（只读账号）")]
```

## 快速开始

### 方式一：本地 Python 运行

需要 Python 3.10+（推荐 3.11）。

```bash
# 1. 安装内置 MySQL / MongoDB 只读后端依赖
pip install -r scripts/requirements-mcp.txt

# 2. 复制配置模板并填入只读数据库凭证
cp gateway-config.example.json gateway-config.json

# 3. 启动网关
python -u mcp-http-gateway.py
```

Windows 用户在创建 `gateway-config.json` 后，也可以直接运行 `start-gateway.bat`（或 `start-gateway.ps1`）。

首次启动会自动生成：
- `mcp-gateway-keys.txt`：初始 `dev` API Key
- `admin-password.txt`：`/admin` 管理后台随机登录密码（同时在启动日志中打印一次）
- `client-config-*.json`：可直接发给客户端的接入配置示例

### 方式二：Docker Compose 部署

```bash
mkdir -p data
cp gateway-config.example.json data/gateway-config.json
# 编辑 data/gateway-config.json 填入你的只读数据库凭证

docker compose up -d --build
docker compose logs -f
```

启动后在 `./data/` 目录查看生成的管理密码与初始 Key：
- `data/admin-password.txt`
- `data/mcp-gateway-keys.txt`

## 接口端点

| 方法与路径 | 认证方式 | 说明 |
| --- | --- | --- |
| `POST /mcp`（或 `POST /`） | API Key（`Authorization: Bearer` 或 `?key=`） | Streamable HTTP JSON-RPC 入口（支持单条与批量请求） |
| `GET /health` | 无 | 健康检查（返回 `200 ok`） |
| `GET /guide`（或 `GET /`） | 无 | 动态说明页，展示当前已配置后端与允许角色 |
| `GET /admin` | 管理会话 | 单文件 Web 管理后台（无外部 CDN 依赖） |
| `/admin/api/*` | `X-Admin-Token` | 管理 API（对外 API Key 一律返回 401） |

## 客户端接入配置

**推荐方式（使用 `Authorization: Bearer` 请求头）：**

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

**兼容方式（不支持自定义请求头的客户端）：**

```json
{
  "mcpServers": {
    "mcp-http-gateway": {
      "url": "http://<GATEWAY_HOST>:8787/mcp?key=<YOUR_API_KEY>"
    }
  }
}
```

## 角色分权与自定义后端

在 `gateway-config.json` 中为每个后端配置可选字段 `roles`（支持 `"dev"` 和/或 `"biz"`）：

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

- 普通后端未配置 `roles` 时，默认仅允许 `dev` 角色访问。
- 多工具聚合后端可在 `env` 中设置 `"MCP_SERVER_KIND": "business"`，网关会为其创建并发 worker 池（`GATEWAY_BIZ_WORKERS`）并透传 `params._caller_role`，方便后端按角色做工具过滤和字段脱敏。
- `mcp-gateway-keys.txt` 每行格式如下（注释掉即立即吊销，无需重启）：
  ```text
  mcp-0123456789abcdef # analytics-team | role=biz
  mcp-fedcba9876543210 # engineering | role=dev
  # mcp-aaaaaaaaaaaaaaaa # revoked-key | role=biz
  ```

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `GATEWAY_CONFIG` | `<DATA_DIR>/gateway-config.json` | 后端配置文件路径 |
| `GATEWAY_DATA_DIR` | 脚本所在目录 | 配置、Key、管理密码与日志的存放目录 |
| `GATEWAY_PORT` | `8787` | HTTP 监听端口 |
| `GATEWAY_PUBLIC_URL` | `http://<lan_ip>:<port>` | `/guide` 与导出客户端配置使用的基础 URL |
| `GATEWAY_KEYS` | `<DATA_DIR>/mcp-gateway-keys.txt` | API Key 文件路径 |
| `GATEWAY_LOG` | `<DATA_DIR>/mcp-gateway.log` | 审计日志路径 |
| `GATEWAY_TIMEOUT` | `90` | 单次后端调用超时时间（秒） |
| `GATEWAY_ADMIN_PASSWORD` | `<DATA_DIR>/admin-password.txt` | 管理后台密码文件路径 |
| `GATEWAY_SERVER_NAME` | `mcp-http-gateway` | MCP `serverInfo.name` 与导出配置的服务名 |
| `GATEWAY_KEY_PREFIX` | `mcp-` | 自动生成 API Key 的前缀 |
| `GATEWAY_INSTRUCTIONS` | *（自动拼接后端说明）* | 覆盖 `initialize` 返回的全局 `instructions` |
| `GATEWAY_BIZ_WORKERS` | `3` | `MCP_SERVER_KIND=business` 后端并发 worker 池大小（1–8） |

## 安全注意事项

1. **务必配置数据库只读账号**：脚本中的 SQL 正则校验（仅放行 `SELECT`/`WITH`/`SHOW`/`EXPLAIN`/`DESCRIBE`）只是应用层第一道防线，**不能替代**数据库层面的最小权限原则（仅授予 `SELECT` 权限、禁用 `FILE` 权限并配置查询超时）。
2. **公网或跨网段使用必须前置 HTTPS 反向代理**：网关默认监听明文 HTTP，生产环境请通过 Nginx / Caddy / Traefik 等前置 TLS 终止。
3. **优先使用 `Authorization: Bearer`**：避免使用 `?key=...` 传参，防止 API Key 被写入反向代理访问日志或浏览器历史记录。
4. **限制 `/admin` 管理后台访问来源**：请勿将 `/admin` 与 `/admin/api/*` 暴露到公网，建议通过防火墙或反向代理仅允许本机、VPN 或运维内网访问。
5. **保护运行时文件权限**：`gateway-config.json`、`admin-password.txt`、`mcp-gateway-keys.txt` 与 `mcp-gateway.log` 包含敏感凭证或查询摘要，严禁提交到 Git（已在 `.gitignore` 中排除），Linux 环境下建议设置 `chmod 600`。

## 开源协议

[MIT License](LICENSE)

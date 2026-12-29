# NEXUS AI — MCP server

An [MCP](https://modelcontextprotocol.io) server that lets any MCP client — Claude Desktop,
Claude Code, Cursor, or a CrewAI / LangGraph agent — search the NEXUS knowledge base and work
with service desk tickets.

```
MCP client (Claude Desktop, CrewAI, ...)
        │  MCP over stdio or Streamable HTTP
        ▼
nexus_mcp  ── thin layer, no business logic, no direct DB access
        │  HTTPS / JSON, Bearer token of a dedicated NEXUS account
        ▼
NEXUS REST API (/api/v1)  ── RBAC, PII redaction, prompt-injection guard, audit log
        ▼
Postgres · Qdrant + BM25 · LangGraph agents
```

The server calls the same REST API as the React front end, so every existing control applies to
MCP traffic: the account's role decides what it can see and change, PII is redacted before text
reaches an LLM, status transitions are validated, and every change lands in the audit log under
the MCP account (with the `nexus-mcp/0.1` user agent).

## What it offers

| Kind | Name | What it does |
|---|---|---|
| Tool (read) | `search_knowledge_base` | Hybrid search (dense + BM25 + RRF + rerank); ranked excerpts with sources |
| Tool (read) | `ask_knowledge_base` | Grounded RAG answer with the sources used |
| Tool (read) | `list_tickets` | Tickets newest first, filter by status, priority or text |
| Tool (read) | `get_ticket` | One ticket in full; accepts a ticket number or UUID |
| Tool (read) | `get_agent_status` | Where a ticket is in the agent pipeline, agent outputs, SLA |
| Tool (write) | `change_ticket_status` | Move a ticket to a new status with a note — **only when `NEXUS_MCP_ALLOW_WRITES=true`** |
| Resource | `nexus://workflow/ticket-statuses` | Which status can follow which |
| Prompt | `ticket_handover` | Writes a short handover note for a ticket |

Read tools carry the MCP `readOnlyHint`; the write tool carries `destructiveHint`, so clients can
ask the user before calling it.

### Two locks on writes

1. **The switch.** `change_ticket_status` is not even listed unless `NEXUS_MCP_ALLOW_WRITES=true`.
2. **The role.** Even when listed, NEXUS refuses the call unless the MCP account is `agent` or
   `admin`. Give the account `analyst` and the server is read-only whatever the switch says.

## Setup (Windows, PowerShell)

The server runs in **its own virtual environment**, not inside the api container: the MCP SDK
needs a newer pydantic than the backend pins.

```powershell
cd C:\Users\Murali\projects\nexus-ai\mcp_server
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[test]"
python -m pytest -q          # 11 tests against a fake NEXUS API; no Docker needed
copy .env.example .env       # then edit .env
```

### Create the MCP account in NEXUS

With the stack running (`docker compose up -d`):

```powershell
# 1. Register a local user (starts with the "user" role)
$body = @{ email="mcp-bot@example.com"; username="mcp-bot"; full_name="NEXUS MCP server"; password="choose-a-long-one" } | ConvertTo-Json
Invoke-RestMethod -Method Post http://localhost:8000/api/v1/auth/register -ContentType application/json -Body $body
```

2. Give it a role as admin: open http://localhost:8000/docs, **Authorize** with an admin token,
   and call `PATCH /api/v1/users/{user_id}/role` with `{"role": "analyst"}` (read only) or
   `{"role": "agent"}` (if you want status changes). The user id is in the register response.
3. Put the username and password in `.env`.

Local login is disabled when NEXUS runs in production mode; there, set `NEXUS_MCP_TOKEN` to an
access token instead (it is not refreshed when it expires).

## Connect a client

### Claude Desktop

Edit `%APPDATA%\Claude\claude_desktop_config.json`, then restart Claude Desktop:

```json
{
  "mcpServers": {
    "nexus-ai": {
      "command": "C:\\Users\\Murali\\projects\\nexus-ai\\mcp_server\\.venv\\Scripts\\python.exe",
      "args": ["-m", "nexus_mcp"]
    }
  }
}
```

The server reads `mcp_server\.env` itself, so credentials stay out of the client config.
Try: *"List the open high-priority tickets in NEXUS"* or *"Search NEXUS for how to fix VPN drops
and cite the runbook."*

### Claude Code

```powershell
claude mcp add nexus-ai -- C:\Users\Murali\projects\nexus-ai\mcp_server\.venv\Scripts\python.exe -m nexus_mcp
```

### MCP Inspector (debugging)

```powershell
npx @modelcontextprotocol/inspector .\.venv\Scripts\python.exe -m nexus_mcp
```

### Over HTTP (for agents in other processes)

```powershell
python -m nexus_mcp --http --port 8765     # serves http://127.0.0.1:8765/mcp
```

It binds to 127.0.0.1 only. The HTTP endpoint has **no authentication of its own** — anyone who
can reach it acts as the MCP account — so do not expose it beyond your machine without putting
auth in front of it.

## Logs

Logs go to stderr (stdout carries the protocol over stdio). Claude Desktop keeps them in
`%APPDATA%\Claude\logs\mcp-server-nexus-ai.log`.

## Files

```
mcp_server/
├── nexus_mcp/
│   ├── client.py     # REST client: login, one re-login on 401, readable errors
│   ├── server.py     # tools, resource, prompt
│   └── __main__.py   # entry point: stdio or --http
├── tests/            # fake NEXUS API via httpx.MockTransport + in-process MCP client
├── .env.example
└── pyproject.toml
```

Built on the MCP Python SDK 2.x (`mcp.server.mcpserver.MCPServer`; in 1.x this class was called `FastMCP`).

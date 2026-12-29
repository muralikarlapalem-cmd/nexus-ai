"""NEXUS AI MCP server.

Exposes the NEXUS knowledge base and ticket desk to any MCP client
(Claude Desktop, Claude Code, Cursor, a CrewAI or LangGraph agent).

Read tools are always on. The one write tool, change_ticket_status, is only
registered when NEXUS_MCP_ALLOW_WRITES=true, and even then the NEXUS API
still checks the MCP account's role and the allowed status transitions.
"""
from __future__ import annotations

import functools
import logging
from typing import Any, Awaitable, Callable, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .client import NexusClient, NexusError, Settings

log = logging.getLogger("nexus_mcp")

Status = Literal["open", "triaged", "in_progress", "awaiting_user", "resolved", "closed", "cancelled"]
Priority = Literal["low", "medium", "high", "critical"]

# Mirrors VALID_STATUS_TRANSITIONS in backend/app/models/ticket.py.
# Shown to clients as a resource; the API remains the authority.
STATUS_TRANSITIONS: dict[str, list[str]] = {
    "open": ["triaged", "closed", "cancelled"],
    "triaged": ["in_progress", "cancelled"],
    "in_progress": ["awaiting_user", "resolved", "closed", "cancelled"],
    "awaiting_user": ["in_progress", "resolved", "cancelled"],
    "resolved": [],
    "closed": [],
    "cancelled": [],
}

INSTRUCTIONS = """\
NEXUS AI is an IT service desk run by LLM agents (Triage, Security, Diagnosis, Knowledge).
Use search_knowledge_base to find runbooks and past resolutions, ask_knowledge_base for a
grounded answer with sources, and list_tickets / get_ticket / get_agent_status to look at
tickets. Tickets can be referred to by number or UUID. Always cite the sources you used.
Status changes are audited; only change a ticket's status when the user asks for it."""

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _tool_errors(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Turn NEXUS errors into tool errors the model can read and act on."""
    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except NexusError as e:
            log.warning("%s failed: %s", fn.__name__, e)
            raise ToolError(str(e)) from e
    return wrapper


def _ticket_summary(t: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "ticket_number", "title", "status", "priority", "category",
            "assigned_agent", "sla_breached", "created_at", "updated_at")
    return {k: t.get(k) for k in keys if k in t}


def create_server(client: NexusClient | None = None, settings: Settings | None = None) -> MCPServer:
    settings = settings or (client.settings if client else Settings.from_env())
    nexus = client or NexusClient(settings)
    mcp = MCPServer("nexus-ai", title="NEXUS AI Service Desk", version="0.1.0", instructions=INSTRUCTIONS)

    # ── knowledge base ────────────────────────────────────────
    @mcp.tool(annotations=READ_ONLY)
    @_tool_errors
    async def search_knowledge_base(query: str, top_k: int = 5, source_type: str | None = None) -> dict[str, Any]:
        """Hybrid search (dense vectors + BM25, fused and reranked) over NEXUS runbooks,
        uploaded documents and resolved tickets. Returns ranked excerpts with their
        source and score, without generating an answer.

        Args:
            query: What to look for, in plain words (at least 3 characters).
            top_k: How many results to return, 1-20.
            source_type: Optional filter, for example "ticket" or "document".
        """
        body: dict[str, Any] = {"query": query, "top_k": max(1, min(top_k, 20))}
        if source_type:
            body["source_type_filter"] = source_type
        return await nexus.request("POST", "/rag/search", json=body)

    @mcp.tool(annotations=READ_ONLY)
    @_tool_errors
    async def ask_knowledge_base(question: str) -> dict[str, Any]:
        """Ask the NEXUS knowledge base a question and get an answer grounded in its
        documents, with the sources used. Personal data in the question is redacted
        by NEXUS before it reaches an LLM.

        Args:
            question: The question to answer (at least 3 characters).
        """
        return await nexus.request("POST", "/rag/query", json={"query": question, "return_sources": True})

    # ── tickets ───────────────────────────────────────────────
    @mcp.tool(annotations=READ_ONLY)
    @_tool_errors
    async def list_tickets(
        status: Status | None = None,
        priority: Priority | None = None,
        search: str | None = None,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any]:
        """List service desk tickets, newest first, with optional filters.

        Args:
            status: Only tickets in this status.
            priority: Only tickets with this priority.
            search: Text to match in the ticket number, title or description.
            page: Page number, starting at 1.
            page_size: Tickets per page, 1-50.
        """
        params: dict[str, Any] = {"page": max(page, 1), "page_size": max(1, min(page_size, 50))}
        if status:
            params["status"] = status
        if priority:
            params["priority"] = priority
        if search:
            params["q"] = search
        data = await nexus.request("GET", "/tickets/", params=params)
        return {
            "tickets": [_ticket_summary(t) for t in data.get("items", [])],
            "total": data.get("total"),
            "page": data.get("page"),
            "pages": data.get("pages"),
        }

    @mcp.tool(annotations=READ_ONLY)
    @_tool_errors
    async def get_ticket(ticket: str) -> dict[str, Any]:
        """Get one ticket in full: description, status, priority, agent outputs and
        resolution notes.

        Args:
            ticket: The ticket number or its UUID.
        """
        ticket_id = await nexus.resolve_ticket_id(ticket)
        return await nexus.request("GET", f"/tickets/{ticket_id}")

    @mcp.tool(annotations=READ_ONLY)
    @_tool_errors
    async def get_agent_status(ticket: str) -> dict[str, Any]:
        """Show where a ticket is in the agent pipeline: which agents have finished,
        their outputs so far, SLA state and the LangSmith run id.

        Args:
            ticket: The ticket number or its UUID.
        """
        ticket_id = await nexus.resolve_ticket_id(ticket)
        return await nexus.request("GET", f"/agents/status/{ticket_id}")

    # ── guarded write ─────────────────────────────────────────
    if settings.allow_writes:
        @mcp.tool(annotations=ToolAnnotations(
            read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False))
        @_tool_errors
        async def change_ticket_status(ticket: str, status: Status, note: str | None = None) -> dict[str, Any]:
            """Move a ticket to a new status, with an optional note. Only do this when the
            user asks for it. resolved, closed and cancelled are final. NEXUS checks the
            transition is allowed, checks this account's role, and records the change in
            the ticket's history and the audit log.

            Args:
                ticket: The ticket number or its UUID.
                status: The new status.
                note: Why the status is changing (recommended).
            """
            ticket_id = await nexus.resolve_ticket_id(ticket)
            body: dict[str, Any] = {"status": status}
            if note:
                body["note"] = note
            t = await nexus.request("POST", f"/tickets/{ticket_id}/status", json=body)
            log.info("status change via MCP: %s -> %s", t.get("ticket_number"), status)
            return _ticket_summary(t)

    # ── resource and prompt ───────────────────────────────────
    @mcp.resource("nexus://workflow/ticket-statuses", mime_type="application/json",
                  description="Which ticket status can follow which. Final statuses have no next step.")
    def ticket_statuses() -> dict[str, list[str]]:
        return STATUS_TRANSITIONS

    @mcp.prompt(description="Write a short handover summary of a ticket for the next engineer.")
    def ticket_handover(ticket: str) -> str:
        return (
            f"Use get_ticket and get_agent_status for ticket {ticket}. Then write a handover note "
            "of at most 150 words: the problem, what the agents found, what has been tried, the "
            "current status and SLA, and the single next step. If the knowledge base has a relevant "
            "runbook (search_knowledge_base), name it and cite it."
        )

    return mcp

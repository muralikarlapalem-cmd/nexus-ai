"""Tests against a fake NEXUS API: no Docker, network or LLM needed.

Run from the mcp_server folder:  python -m pytest -q
"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest
from mcp import Client

from nexus_mcp import NexusClient, Settings, create_server

TICKET_ID = str(uuid.uuid4())
TICKET = {
    "id": TICKET_ID, "ticket_number": "INC-0042", "title": "VPN drops every hour",
    "description": "User loses VPN", "status": "in_progress", "priority": "high",
    "category": "network", "assigned_agent": "diagnosis", "sla_breached": False,
    "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-01T11:00:00Z",
}


class FakeNexus:
    """Just enough of the NEXUS REST API, recording what was called."""

    def __init__(self, role: str = "agent", expire_first_token: bool = False):
        self.role = role
        self.calls: list[tuple[str, str]] = []
        self.logins = 0
        self.expire_first_token = expire_first_token

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api/v1")
        self.calls.append((req.method, path))
        assert req.headers["user-agent"].startswith("nexus-mcp/")

        if path == "/auth/login":
            self.logins += 1
            return httpx.Response(200, json={"access_token": f"tok{self.logins}", "token_type": "bearer"})
        if req.headers.get("authorization") == "Bearer tok1" and self.expire_first_token:
            return httpx.Response(401, json={"detail": "Token expired"})

        if path == "/rag/search":
            body = json.loads(req.content)
            return httpx.Response(200, json={"query": body["query"], "total": 1, "results": [
                {"source": "vpn-runbook.pdf", "source_type": "document", "score": 0.91, "excerpt": "Restart the IKE service"}]})
        if path == "/rag/query":
            return httpx.Response(200, json={"answer": "Restart the IKE service.", "sources": [], "basis": "kb",
                                             "query": "q", "docs_retrieved": 3})
        if path == "/tickets/":
            q = req.url.params.get("q")
            items = [TICKET] if q in (None, "INC-0042", "inc-0042") else []
            return httpx.Response(200, json={"items": items, "total": len(items), "page": 1, "page_size": 10, "pages": 1})
        if path == f"/tickets/{TICKET_ID}":
            return httpx.Response(200, json=TICKET)
        if path == f"/agents/status/{TICKET_ID}":
            return httpx.Response(200, json={"ticket_number": "INC-0042", "triage_complete": True})
        if path == f"/tickets/{TICKET_ID}/status":
            if self.role not in ("agent", "admin"):
                return httpx.Response(403, json={"detail": "Insufficient permissions"})
            body = json.loads(req.content)
            if body["status"] == "triaged":
                return httpx.Response(400, json={"detail": "Cannot change status from 'in_progress' to 'triaged'"})
            return httpx.Response(200, json={**TICKET, "status": body["status"]})
        return httpx.Response(404, json={"detail": "Not Found"})


def make(fake: FakeNexus, allow_writes: bool = False):
    settings = Settings(base_url="http://nexus.test/api/v1", username="mcp-bot", password="pw",
                        allow_writes=allow_writes)
    return create_server(NexusClient(settings, transport=httpx.MockTransport(fake)))


def data(result):
    assert not result.is_error, result.content
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


def error_text(result) -> str:
    assert result.is_error
    return result.content[0].text


@pytest.mark.anyio
async def test_read_only_by_default():
    async with Client(make(FakeNexus())) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert names == {"search_knowledge_base", "ask_knowledge_base", "list_tickets", "get_ticket", "get_agent_status"}


@pytest.mark.anyio
async def test_read_tools_are_annotated_read_only():
    async with Client(make(FakeNexus(), allow_writes=True)) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert all(tools[n].annotations.read_only_hint for n in tools if n != "change_ticket_status")
    assert tools["change_ticket_status"].annotations.destructive_hint is True


@pytest.mark.anyio
async def test_search_logs_in_once_and_returns_results():
    fake = FakeNexus()
    async with Client(make(fake)) as c:
        out = data(await c.call_tool("search_knowledge_base", {"query": "vpn drops", "top_k": 99}))
        await c.call_tool("search_knowledge_base", {"query": "vpn again"})
    assert out["results"][0]["source"] == "vpn-runbook.pdf"
    assert fake.logins == 1


@pytest.mark.anyio
async def test_ticket_by_number_is_resolved_to_uuid():
    fake = FakeNexus()
    async with Client(make(fake)) as c:
        out = data(await c.call_tool("get_ticket", {"ticket": "inc-0042"}))
        status = data(await c.call_tool("get_agent_status", {"ticket": TICKET_ID}))
    assert out["id"] == TICKET_ID
    assert status["triage_complete"] is True
    assert ("GET", f"/tickets/{TICKET_ID}") in fake.calls


@pytest.mark.anyio
async def test_unknown_ticket_gives_a_clear_error():
    async with Client(make(FakeNexus())) as c:
        msg = error_text(await c.call_tool("get_ticket", {"ticket": "INC-9999"}))
    assert "No ticket numbered 'INC-9999'" in msg


@pytest.mark.anyio
async def test_list_tickets_is_compact():
    async with Client(make(FakeNexus())) as c:
        out = data(await c.call_tool("list_tickets", {"status": "in_progress"}))
    assert out["total"] == 1
    assert "description" not in out["tickets"][0]


@pytest.mark.anyio
async def test_expired_token_triggers_one_relogin():
    fake = FakeNexus(expire_first_token=True)
    async with Client(make(fake)) as c:
        data(await c.call_tool("list_tickets", {}))
    assert fake.logins == 2


@pytest.mark.anyio
async def test_status_change_and_api_side_checks():
    async with Client(make(FakeNexus(), allow_writes=True)) as c:
        ok = data(await c.call_tool("change_ticket_status", {"ticket": "INC-0042", "status": "resolved", "note": "fixed"}))
        bad = error_text(await c.call_tool("change_ticket_status", {"ticket": "INC-0042", "status": "triaged"}))
    assert ok["status"] == "resolved"
    assert "Cannot change status" in bad


@pytest.mark.anyio
async def test_role_without_rights_is_refused_by_nexus():
    async with Client(make(FakeNexus(role="analyst"), allow_writes=True)) as c:
        msg = error_text(await c.call_tool("change_ticket_status", {"ticket": "INC-0042", "status": "resolved"}))
    assert "refused this for the MCP account's role" in msg


@pytest.mark.anyio
async def test_resource_and_prompt():
    async with Client(make(FakeNexus())) as c:
        res = await c.read_resource("nexus://workflow/ticket-statuses")
        prompt = await c.get_prompt("ticket_handover", {"ticket": "INC-0042"})
    assert json.loads(res.contents[0].text)["resolved"] == []
    assert "INC-0042" in prompt.messages[0].content.text


@pytest.mark.anyio
async def test_unreachable_api_is_explained():
    def down(req):
        raise httpx.ConnectError("connection refused")
    settings = Settings(base_url="http://nexus.test/api/v1", username="u", password="p")
    server = create_server(NexusClient(settings, transport=httpx.MockTransport(down)))
    async with Client(server) as c:
        msg = error_text(await c.call_tool("list_tickets", {}))
    assert "Cannot reach the NEXUS API" in msg

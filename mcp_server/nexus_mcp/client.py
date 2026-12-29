"""Small async client for the NEXUS AI REST API.

The MCP server never touches the database, Qdrant or the agents directly.
Every call goes through the same REST API the React front end uses, so the
API's own role checks, PII redaction, prompt-injection guard and audit
logging apply to MCP traffic exactly as they do to people.
"""
from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

USER_AGENT = "nexus-mcp/0.1"
_UUID_RE = re.compile(r"^[0-9a-fA-F-]{36}$")


class NexusError(Exception):
    """An error worth showing to the model in plain words."""


@dataclass
class Settings:
    base_url: str = "http://localhost:8000/api/v1"
    username: str | None = None
    password: str | None = None
    token: str | None = None
    allow_writes: bool = False
    timeout: float = 60.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            base_url=os.getenv("NEXUS_API_URL", cls.base_url).rstrip("/"),
            username=os.getenv("NEXUS_MCP_USERNAME") or None,
            password=os.getenv("NEXUS_MCP_PASSWORD") or None,
            token=os.getenv("NEXUS_MCP_TOKEN") or None,
            allow_writes=os.getenv("NEXUS_MCP_ALLOW_WRITES", "false").strip().lower() in ("1", "true", "yes"),
            timeout=float(os.getenv("NEXUS_MCP_TIMEOUT", "60")),
        )


class NexusClient:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self._token = settings.token
        self._http = httpx.AsyncClient(
            base_url=settings.base_url,
            timeout=settings.timeout,
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    # ── auth ──────────────────────────────────────────────────
    async def _login(self) -> None:
        s = self.settings
        if not (s.username and s.password):
            raise NexusError(
                "The MCP server has no NEXUS credentials. Set NEXUS_MCP_USERNAME and "
                "NEXUS_MCP_PASSWORD (or NEXUS_MCP_TOKEN) in its environment."
            )
        try:
            r = await self._http.post("/auth/login", json={"username": s.username, "password": s.password})
        except httpx.HTTPError as e:
            raise NexusError(f"Cannot reach the NEXUS API at {s.base_url}: {e}. Is the stack running?") from e
        if r.status_code != 200:
            raise NexusError(f"NEXUS login failed ({r.status_code}): {_detail(r)}")
        self._token = r.json()["access_token"]

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self._token:
            await self._login()
        r = await self._send(method, path, **kwargs)
        # Access tokens expire after an hour; log in again once and retry.
        if r.status_code == 401 and self.settings.username and self.settings.password:
            await self._login()
            r = await self._send(method, path, **kwargs)
        if r.status_code >= 400:
            raise NexusError(_explain(r))
        return r.json() if r.content else None

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(
                method, path, headers={"Authorization": f"Bearer {self._token}"}, **kwargs
            )
        except httpx.TimeoutException as e:
            raise NexusError(f"NEXUS did not answer within {self.settings.timeout:.0f}s ({path}).") from e
        except httpx.HTTPError as e:
            raise NexusError(f"Cannot reach the NEXUS API at {self.settings.base_url}: {e}") from e

    # ── helpers ───────────────────────────────────────────────
    async def resolve_ticket_id(self, ticket: str) -> str:
        """Accept a ticket UUID or a ticket number and return the UUID."""
        ticket = ticket.strip()
        if _UUID_RE.match(ticket):
            try:
                return str(uuid.UUID(ticket))
            except ValueError:
                pass
        data = await self.request("GET", "/tickets/", params={"q": ticket, "page_size": 20})
        for item in data.get("items", []):
            if str(item.get("ticket_number", "")).lower() == ticket.lower():
                return str(item["id"])
        raise NexusError(f"No ticket numbered '{ticket}' was found (or this account cannot see it).")


def _detail(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
    except Exception:
        return r.text[:300] or r.reason_phrase
    if isinstance(d, list):  # FastAPI validation errors
        return "; ".join(f"{'.'.join(map(str, e.get('loc', [])))}: {e.get('msg')}" for e in d)
    return str(d) if d else r.reason_phrase


def _explain(r: httpx.Response) -> str:
    d = _detail(r)
    if r.status_code == 403:
        return f"NEXUS refused this for the MCP account's role: {d}"
    if r.status_code == 404:
        return f"Not found: {d}"
    if r.status_code == 503:
        return f"NEXUS service unavailable: {d}"
    return f"NEXUS returned {r.status_code}: {d}"

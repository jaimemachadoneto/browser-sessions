"""`/<session>/mcp`: one MCP endpoint per session, each behind its own bearer token.

A single MCP server serves every session. The router authenticates the request,
records which session it is for in the ASGI scope, and the tool handlers read
it back from the request context, so a token for one session can never list or
call another session's tools.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import Receive, Scope, Send

from .config import Settings
from .downloads import TTL_S, Downloads, owner
from .drivers import ToolError, ToolSpec
from .drivers.base import FileDownload, untrusted
from .sessions import Session, SessionManager

log = logging.getLogger(__name__)

SCOPE_KEY = "bws_session"
ACTOR_KEY = "bws_actor"


STATUS_TOOL = types.Tool(
    name="approval_status",
    description="Check a request that was waiting for the owner's approval: pending, sent, "
    "rejected (with the owner's note) or failed.",
    inputSchema={
        "type": "object",
        "properties": {"request_id": {"type": "integer", "minimum": 1}},
        "required": ["request_id"],
        "additionalProperties": False,
    },
)


def _described(spec: ToolSpec, session: Session) -> str:
    """The tool description, plus how approval works when it applies."""
    if spec.side_effect and session.record.require_approval:
        return spec.description + (
            " The owner must approve it first: this queues the request and returns its id; "
            f"nothing is sent until approved. Follow up with {STATUS_TOOL.name}."
        )
    return spec.description


def _summarize(args: dict[str, Any]) -> str:
    # The audit log keeps what was asked, not whole message bodies.
    short = {
        k: (v[:80] + "…" if isinstance(v, str) and len(v) > 80 else v) for k, v in args.items()
    }
    return json.dumps(short, ensure_ascii=False)


class McpRouter:
    def __init__(self, settings: Settings, sessions: SessionManager) -> None:
        self.sessions = sessions
        self.settings = settings
        self.downloads = Downloads()
        self.server: Server[Any, Any] = Server("browser-sessions")
        self.server.list_tools()(self._list_tools)
        # Validation happens per session in run_tool: the server's tool cache is
        # shared, and two drivers may define a tool with the same name.
        self.server.call_tool(validate_input=False)(self._call_tool)
        self.manager = StreamableHTTPSessionManager(
            app=self.server,
            stateless=True,
            json_response=True,
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[settings.public_host, "127.0.0.1:*", "localhost:*"],
                allowed_origins=[settings.public_origin],
            ),
        )

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    def _session(self) -> Session:
        request = self.server.request_context.request
        name = request.scope.get("state", {}).get(SCOPE_KEY) if request is not None else None
        session = self.sessions.get(name) if name else None
        if session is None:
            raise ToolError("Session not found")
        return session

    def _actor(self) -> str:
        """Who is calling, for the activity log: the label of the token they used."""
        request = self.server.request_context.request
        state = request.scope.get("state", {}) if request is not None else {}
        return state.get(ACTOR_KEY, "agent")

    async def _list_tools(self) -> list[types.Tool]:
        session = self._session()
        specs = [
            s for s in session.driver.tools.values() if s.name not in session.record.disabled_tools
        ]
        tools = [
            types.Tool(name=s.name, description=_described(s, session), inputSchema=s.input_schema)
            for s in specs
        ]
        if any(s.side_effect for s in specs):
            tools.append(STATUS_TOOL)
        return tools

    async def _call_tool(self, name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
        session = self._session()
        store = self.sessions.store
        try:
            outcome = "ok"
            if name == STATUS_TOOL.name:
                result = self._approval_status(session, arguments)
            elif self.sessions.needs_approval(session, name):
                approval = await self.sessions.request(session, name, arguments)
                outcome = f"queued #{approval.id}"
                result = (
                    f"Not sent yet: request #{approval.id} is waiting for the owner's approval. "
                    "Do not send it again. Check later with "
                    f"{STATUS_TOOL.name}(request_id={approval.id})."
                )
            else:
                output = await session.run_tool(name, arguments)
                result = self._link(session, output) if isinstance(output, FileDownload) else output
        except ToolError as e:
            store.audit(
                session.record.name, self._actor(), name, _summarize(arguments), f"error: {e}"
            )
            raise
        except Exception as e:
            log.exception("%s: tool %s failed", session.record.name, name)
            store.audit(session.record.name, self._actor(), name, _summarize(arguments), "error")
            raise ToolError("The tool failed unexpectedly. The admin can check the logs.") from e
        store.audit(session.record.name, self._actor(), name, _summarize(arguments), outcome)
        return [types.TextContent(type="text", text=result)]

    def _link(self, session: Session, file: FileDownload) -> str:
        token = self.downloads.put(owner(session.record.name, session.record.created_at), file)
        url = f"{self.settings.public_url}/{session.record.name}/files/{token}"
        name = " ".join(file.name.split())[:200]
        return (
            f"Here is a download link for the file ({len(file.data)} bytes). The link works one "
            f"time, for {TTL_S // 60} minutes. Download the file with a plain GET request, then "
            f"read it yourself.\n{url}\n" + untrusted(f"File name: {name}")
        )

    def _approval_status(self, session: Session, args: dict[str, Any]) -> str:
        request_id = args.get("request_id")
        approval = (
            self.sessions.store.get_approval(int(request_id))
            if isinstance(request_id, int)
            else None
        )
        if approval is None or approval.session != session.record.name:
            raise ToolError("No such request.")
        note = (
            f" Note from the owner: {approval.note}"
            if approval.note and approval.status == "rejected"
            else ""
        )
        return {
            "pending": f"Request #{approval.id} is still waiting for approval.",
            "approved": f"Request #{approval.id} was approved and is being sent.",
            "sent": f"Request #{approval.id} was approved and sent.",
            "rejected": f"Request #{approval.id} was rejected and not sent.{note}",
            "failed": f"Request #{approval.id} was approved but sending failed: {approval.note}",
        }[approval.status]

    async def handle(self, name: str, scope: Scope, receive: Receive, send: Send) -> None:
        token = _bearer(scope)
        info = self.sessions.store.verify_token(name, token) if token else None
        # Unknown session, wrong, revoked and expired tokens all get the same answer.
        if info is None or self.sessions.get(name) is None:
            await _unauthorized(send)
            return
        state = scope.setdefault("state", {})
        state[SCOPE_KEY] = name
        state[ACTOR_KEY] = f"agent:{info.label}"
        await self.manager.handle_request(scope, receive, send)


def _bearer(scope: Scope) -> str | None:
    for key, value in scope.get("headers", []):
        if key == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
    return None


async def _unauthorized(send: Send) -> None:
    # Same answer for a wrong token and an unknown session.
    body = b'{"error":"unauthorized"}'
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"www-authenticate", b'Bearer realm="browser-sessions"'),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})

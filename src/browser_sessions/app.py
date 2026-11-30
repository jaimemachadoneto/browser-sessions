"""The ASGI app. Only three kinds of path exist:

    /<session>/mcp   agents, bearer token per session
    /<session>/files/<token>   one-time download links that file tools give
    /admin/...       the admin UI, signed-in admins only (absent if no sign-in is configured)
    /healthz         liveness probe

Everything else is 404, so the ingress can route the whole host here.
"""

from __future__ import annotations

import contextlib
import logging
import re
from pathlib import PurePosixPath
from urllib.parse import quote

from starlette.responses import PlainTextResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from .admin import create_admin_app
from .config import Settings
from .downloads import owner
from .mcp_router import McpRouter
from .sessions import SessionManager
from .store import Store

log = logging.getLogger(__name__)

MCP_PATH = re.compile(r"^/([a-z0-9][a-z0-9-]{1,39})/mcp/?$")
FILE_PATH = re.compile(r"^/([a-z0-9][a-z0-9-]{1,39})/files/([A-Za-z0-9_-]{40,64})$")
# The sender of a notice chooses the name and the content of a file. Only these types keep
# their own type: a browser does not run them on this site. All other files are bytes.
BYTES = "application/octet-stream"
SAFE_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
              ".jpeg": "image/jpeg", ".gif": "image/gif", ".txt": "text/plain"}  # fmt: skip
TOKEN_IN_PATH = re.compile(r"(/files/)[A-Za-z0-9_-]{40,64}")


class RedactLinkTokens(logging.Filter):
    """Remove the tokens of download links from the access log: a token is a key."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                TOKEN_IN_PATH.sub(r"\1[token]", a) if isinstance(a, str) else a for a in record.args
            )
        return True


class App:
    def __init__(self, settings: Settings, manager: SessionManager | None = None) -> None:
        self.settings = settings
        self.manager = manager or SessionManager(settings, Store(settings.data_dir / "state.db"))
        self.router = McpRouter(settings, self.manager)
        self.admin: ASGIApp | None = None
        if settings.admin_auth is not None:
            self.admin = create_admin_app(settings, self.manager)
        else:
            log.warning("No admin sign-in configured (OIDC or password): the admin UI is disabled")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        path: str = scope["path"]
        if scope["type"] == "http" and (m := MCP_PATH.match(path)):
            await self.router.handle(m[1], scope, receive, send)
            return
        if scope["type"] == "http" and (m := FILE_PATH.match(path)):
            await self._file(m[1], m[2], scope, receive, send)
            return
        if self.admin is not None and (path == "/admin" or path.startswith("/admin/")):
            await self.admin(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        if path == "/healthz":
            await PlainTextResponse("ok")(scope, receive, send)
        elif path == "/" and self.admin is not None:
            await RedirectResponse("/admin", 303)(scope, receive, send)
        else:
            await PlainTextResponse("Not found", 404)(scope, receive, send)

    async def _file(
        self, session: str, token: str, scope: Scope, receive: Receive, send: Send
    ) -> None:
        # Only a GET request uses the link. A request with a different method must not use it.
        # A link of a deleted session must not work: the owner removed its access.
        current = self.manager.sessions.get(session)
        file = None
        if current is not None and scope["method"] == "GET":
            file = self.router.downloads.take(owner(session, current.record.created_at), token)
        if file is None:
            await PlainTextResponse("Not found", 404)(scope, receive, send)
            return
        log.info("%s: a download link was used (%d bytes)", session, len(file.data))
        response = Response(
            file.data,
            media_type=SAFE_TYPES.get(PurePosixPath(file.name).suffix.lower(), BYTES),
            headers={
                "content-disposition": f"attachment; filename*=UTF-8''{quote(file.name, safe='')}",
                "cache-control": "no-store",
                "x-content-type-options": "nosniff",
                "content-security-policy": "sandbox; default-src 'none'",
            },
        )
        await response(scope, receive, send)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        await receive()  # lifespan.startup
        async with contextlib.AsyncExitStack() as stack:
            try:
                await self.manager.start()
                stack.push_async_callback(self.manager.stop)
                await stack.enter_async_context(self.router.run())
            except Exception as e:
                log.exception("startup failed")
                await send({"type": "lifespan.startup.failed", "message": str(e)})
                return
            await send({"type": "lifespan.startup.complete"})
            await receive()  # lifespan.shutdown
        self.manager.store.close()
        await send({"type": "lifespan.shutdown.complete"})

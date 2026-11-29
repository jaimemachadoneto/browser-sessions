"""The ASGI app. Only three kinds of path exist:

    /<session>/mcp   agents, bearer token per session
    /admin/...       the admin UI, signed-in admins only (absent if no sign-in is configured)
    /healthz         liveness probe

Everything else is 404, so the ingress can route the whole host here.
"""

from __future__ import annotations

import contextlib
import logging
import re

from starlette.responses import PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .admin import create_admin_app
from .config import Settings
from .mcp_router import McpRouter
from .sessions import SessionManager
from .store import Store

log = logging.getLogger(__name__)

MCP_PATH = re.compile(r"^/([a-z0-9][a-z0-9-]{1,39})/mcp/?$")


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

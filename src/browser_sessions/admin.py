"""The admin UI under /admin: sessions, tokens, tool switches, audit log, and the
live view used to sign in. Every route except sign-in itself requires an admin."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from .auth import (
    SESSION_MAX_AGE_S,
    AuthError,
    OidcClient,
    csrf_ok,
    csrf_token,
    current_user,
    password_ok,
    safe_next,
    sign_in,
)
from .config import Settings
from .drivers import DRIVERS
from .resources import MemoryStats, human
from .sessions import MAX_SIGN_IN_TRIES, Session, SessionManager, Status, parse_send_to
from .store import Approval, StoreError

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
PUBLIC_PATHS = ("/admin/login", "/admin/callback", "/admin/static/")
MAX_TYPED_CHARS = 2000

STATUS_TEXT = {
    Status.STARTING: "Starting",
    Status.LOGGED_IN: "Signed in",
    Status.LOGIN_REQUIRED: "Sign-in needed",
    Status.SIGN_IN_LOCKED: "Sign-in locked",
    Status.UNRESPONSIVE: "Not responding",
    Status.DOWN: "Down",
}

SECURITY_HEADERS = [
    (b"x-frame-options", b"SAMEORIGIN"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (b"cache-control", b"no-store"),
]

CSP = (
    "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "frame-ancestors 'self'; form-action 'self'; base-uri 'none'"
)
INLINE_SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def novnc_csp(novnc_dir: Path | None) -> str:
    """The CSP for noVNC's pages: as strict as the rest, plus noVNC's own inline
    scripts (it boots from one), allowed by hash so no other inline script runs."""
    if novnc_dir is None:
        return CSP
    try:
        html = (novnc_dir / "vnc.html").read_text()
    except OSError:
        return CSP
    hashes = " ".join(
        "'sha256-" + base64.b64encode(hashlib.sha256(s.encode()).digest()).decode() + "'"
        for s in INLINE_SCRIPT.findall(html)
    )
    return CSP + f"; script-src 'self' {hashes}" if hashes else CSP


class AdminGuard:
    """Requires a signed-in admin for everything outside PUBLIC_PATHS, checks the
    Origin of state-changing requests and websockets, and adds security headers."""

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.csp = CSP.encode()
        self.novnc_csp = novnc_csp(settings.novnc_dir).encode()
        self.origin = settings.public_origin.encode()
        self.auth_off = settings.admin_auth == "off"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        origin = dict(scope["headers"]).get(b"origin")
        user = current_user(scope["session"])
        if user is None and self.auth_off:
            # Local testing (loopback only, enforced in Settings): everyone is the admin.
            sign_in(scope["session"], "local")
            user = "local"

        if scope["type"] == "websocket":
            if user is None or origin != self.origin:
                # The browser only reports "403"; say here which check failed.
                cookies = sum(1 for k, _ in scope["headers"] if k == b"cookie")
                log.warning(
                    "websocket %s refused: %s (cookie headers: %d)", path,
                    "not signed in" if user is None
                    else f"Origin {origin!r} is not {self.origin!r}",
                    cookies,
                )  # fmt: skip
                await send({"type": "websocket.close", "code": 1008})
                return
            await self.app(scope, receive, send)
            return

        if scope["method"] not in ("GET", "HEAD") and origin is not None and origin != self.origin:
            await Response("Cross-origin request refused", 403)(scope, receive, send)
            return
        if user is None and not path.startswith(PUBLIC_PATHS):
            if scope["method"] in ("GET", "HEAD"):
                target = "/admin/login?" + urlencode({"next": path})
                await RedirectResponse(target, 303)(scope, receive, send)
            else:
                await Response("Sign in first", 401)(scope, receive, send)
            return

        csp = self.novnc_csp if path.startswith("/admin/novnc/") else self.csp
        headers = [*SECURITY_HEADERS, (b"content-security-policy", csp)]

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                names = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    h for h in headers if h[0] not in names
                ]
            await send(message)

        await self.app(scope, receive, send_with_headers)


def create_admin_app(settings: Settings, manager: SessionManager) -> Starlette:
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.filters["human"] = human
    templates.env.globals["sparkline"] = sparkline
    store = manager.store
    oidc = OidcClient(settings) if settings.admin_auth == "oidc" else None

    def render(request: Request, name: str, status_code: int = 200, **ctx: Any) -> Response:
        ctx.update(
            user=current_user(request.session),
            csrf=csrf_token(request.session),
            public_url=settings.public_url,
            status_text=STATUS_TEXT,
            max_sign_in_tries=MAX_SIGN_IN_TRIES,
            has_master_key=settings.master_key is not None,
            auth_off=settings.admin_auth == "off",
            pending_count=store.count_pending(),
            token_ttls=TOKEN_TTLS,
            default_ttl=DEFAULT_TTL,
            flash=request.session.pop("flash", None),
            nav=ctx.get("nav", ""),
        )
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    async def form(request: Request) -> dict[str, Any]:
        data = await request.form()
        if not csrf_ok(request.session, data.get("csrf")):  # type: ignore[arg-type]
            raise _Refused
        return dict(data)

    def admin(request: Request) -> str:
        return f"admin:{current_user(request.session)}"

    def detail_page(
        request: Request, session: Session, status_code: int = 200, error: str | None = None
    ) -> Response:
        name = session.record.name
        return render(
            request, "detail.html", status_code, nav="sessions", session=session,
            audit=store.audit_log(name, 50), tokens=store.tokens(name), error=error,
            pending=list(reversed(store.approvals("pending", session=name))),
            decided=[a for a in store.approvals(limit=20, session=name) if not a.open][:10],
            acts=_acts(session.record.driver),
            sends=_sends(session.record.driver),
            service_memory=manager.service_memory,
        )  # fmt: skip

    def flash(request: Request, message: str, kind: str = "ok") -> None:
        """A one-time message shown as a toast on the next page."""
        request.session["flash"] = {"message": message, "kind": kind}

    def session_or_404(request: Request):  # noqa: ANN202
        session = manager.get(request.path_params["name"])
        if session is None:
            raise _NotFound
        return session

    # --- sign-in ----------------------------------------------------------

    async def login(request: Request) -> Response:
        next_path = safe_next(request.query_params.get("next"))
        if request.method == "POST":
            data = await request.form()
            if not csrf_ok(request.session, data.get("csrf")):  # type: ignore[arg-type]
                return render(request, "login.html", 400, error="Form expired, try again.")
            if settings.admin_auth != "password" or not password_ok(
                settings, str(data.get("password", ""))
            ):
                await asyncio.sleep(1)  # slows guessing
                return render(request, "login.html", 401, error="Wrong password.", next=next_path)
            sign_in(request.session, "admin")
            return RedirectResponse(safe_next(str(data.get("next", ""))), 303)
        if oidc is not None:
            try:
                return RedirectResponse(await oidc.start(request.session, next_path), 303)
            except Exception:
                log.exception("OIDC discovery failed")
                return render(request, "login.html", 502, error="Identity provider unreachable.")
        return render(request, "login.html", next=next_path)

    async def callback(request: Request) -> Response:
        if oidc is None:
            raise _NotFound
        try:
            email, next_path = await oidc.finish(request.session, dict(request.query_params))
        except AuthError as e:
            log.warning("admin login refused: %s", e)
            return render(request, "login.html", 403, error=str(e), oidc_retry=True)
        sign_in(request.session, email)
        log.info("admin login: %s", email)
        return RedirectResponse(next_path, 303)

    async def logout(request: Request) -> Response:
        await form(request)
        request.session.clear()
        return render(request, "login.html", signed_out=True)

    # --- sessions ---------------------------------------------------------

    async def index(request: Request) -> Response:
        rows = [(r, manager.get(r.name)) for r in store.list()]
        pending_by_session: dict[str, int] = {}
        for a in store.approvals("pending"):
            pending_by_session[a.session] = pending_by_session.get(a.session, 0) + 1
        return render(
            request, "index.html", nav="sessions", rows=rows, drivers=DRIVERS,
            pending_by_session=pending_by_session,
            acting={r.name for r, _ in rows if _acts(r.driver)},
        )  # fmt: skip

    async def new_session(request: Request) -> Response:
        if request.method == "GET":
            return render(request, "new.html", nav="new", drivers=DRIVERS, values={})
        data = await form(request)
        name = str(data.get("name", "")).strip().lower()
        driver = str(data.get("driver", ""))
        start_url = str(data.get("start_url", "")).strip() or None
        if start_url and not start_url.startswith("https://"):
            return render(
                request, "new.html", 400, nav="new", drivers=DRIVERS, values=data,
                error="The start URL must be https://",
            )  # fmt: skip
        try:
            session, token = await manager.create(
                name, driver, start_url, _ttl_days(data.get("ttl_days"))
            )
        except (StoreError, ValueError) as e:
            return render(
                request, "new.html", 400, nav="new", drivers=DRIVERS, values=data, error=str(e)
            )
        store.audit(name, admin(request), "create", f"driver={driver}")
        info = store.tokens(name)[0]
        return render(
            request, "token.html", nav="sessions", session=session, token=token, info=info,
            created=True, revoked=0,
        )  # fmt: skip

    async def detail(request: Request) -> Response:
        return detail_page(request, session_or_404(request))

    async def tools(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        enabled = {k.removeprefix("tool:") for k in data if k.startswith("tool:")}
        disabled = set(session.driver.tools) - enabled
        manager.set_disabled_tools(session.record.name, disabled)
        store.audit(session.record.name, admin(request), "tools", f"disabled={sorted(disabled)}")
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def new_token(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        name = session.record.name
        info, token = store.create_token(
            name, str(data.get("label", "")), _ttl_days(data.get("ttl_days"))
        )
        revoked = 0
        if data.get("revoke_others") == "on":
            revoked = store.revoke_other_tokens(name, info.id)
        store.audit(
            name, admin(request), "token-create", f"{info.label} ({info.hint}…)",
            f"revoked {revoked} other(s)" if revoked else "ok",
        )  # fmt: skip
        return render(
            request, "token.html", nav="sessions", session=session, token=token, info=info,
            created=False, revoked=revoked,
        )  # fmt: skip

    async def revoke_token(request: Request) -> Response:
        session = session_or_404(request)
        await form(request)
        name = session.record.name
        info = store.get_token(name, int(request.path_params["id"]))
        if info is None or not store.revoke_token(name, info.id):
            flash(request, "That token was already revoked.", "warn")
        else:
            store.audit(name, admin(request), "token-revoke", f"{info.label} ({info.hint}…)")
            flash(request, f"Token \u201c{info.label}\u201d revoked. It stopped working at once.")
        return RedirectResponse(f"/admin/sessions/{name}#tokens", 303)

    async def restart(request: Request) -> Response:
        session = session_or_404(request)
        await form(request)
        await manager.restart(session.record.name)
        store.audit(session.record.name, admin(request), "restart")
        flash(request, "Browser restarted.")
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def change_start_url(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        url = str(data.get("start_url", "")).strip()
        if not url.startswith("https://") or len(url) > 2000:
            return detail_page(request, session, 400, "The start URL must be an https:// address.")
        manager.set_start_url(session.record.name, url)
        store.audit(session.record.name, admin(request), "start-url", url[:300])
        flash(request, "Start page saved. It opens on the next restart.")
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def change_password(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        name = session.record.name
        if data.get("remove"):
            manager.set_password(name, "")
            store.audit(name, admin(request), "password", "removed")
            flash(request, "Password removed. The service no longer signs in by itself.")
            return RedirectResponse(f"/admin/sessions/{name}", 303)
        password = str(data.get("password", ""))
        if settings.master_key is None:
            return detail_page(request, session, 400, "Set BWS_MASTER_KEY to save a password.")
        if not password or len(password) > 500 or not password.isprintable():
            return detail_page(
                request,
                session,
                400,
                "The password must be one line of text, from 1 to 500 characters.",
            )
        manager.set_password(name, password)
        store.audit(name, admin(request), "password", "set")  # never the value
        flash(request, "Password saved. The service signs in by itself at the next check.")
        return RedirectResponse(f"/admin/sessions/{name}", 303)

    async def unlock_sign_in(request: Request) -> Response:
        session = session_or_404(request)
        await form(request)
        manager.set_sign_in_failures(session.record.name, 0)
        store.audit(session.record.name, admin(request), "unlock sign-in", "")
        flash(request, "Automatic sign-in unlocked. The next sign-in check tries again.")
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def change_username(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        username = str(data.get("username", "")).strip()
        if len(username) > 200 or not username.isprintable():
            return detail_page(request, session, 400, "The username must be one line of text.")
        manager.set_username(session.record.name, username)
        store.audit(session.record.name, admin(request), "username", username)
        flash(
            request, "Username saved. The service types it in the sign-in form when the form shows."
        )
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def change_send_to(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        try:
            entries = parse_send_to(str(data.get("send_to", "")))
        except ValueError as e:
            return detail_page(request, session, 400, f"May send to: {e}.")
        manager.set_send_to(session.record.name, entries)
        store.audit(session.record.name, admin(request), "send-to", ", ".join(entries)[:300])
        flash(request, "Saved who new emails may go to.")
        return RedirectResponse(f"/admin/sessions/{session.record.name}#sending", 303)

    async def type_text(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        text = str(data.get("text", ""))
        if not text or len(text) > MAX_TYPED_CHARS:
            return Response(f"Send 1-{MAX_TYPED_CHARS} characters", 400)
        try:
            await session.type_text(text)
        except Exception as e:  # noqa: BLE001 - shown to the admin, who can retry
            log.warning("%s: typing failed: %s", session.record.name, e)
            return Response("Could not type into the browser. Is it running?", 502)
        # Never the text itself: it is often a password.
        store.audit(session.record.name, admin(request), "type-text", f"{len(text)} chars")
        return Response("Typed", 200)

    async def approvals(request: Request) -> Response:
        # Approvals live on each session's page; this old address leads there.
        pending = store.approvals("pending")
        sessions = {a.session for a in pending}
        target = f"/admin/sessions/{sessions.pop()}#approvals" if len(sessions) == 1 else "/admin"
        return RedirectResponse(target, 303)

    def back_to(approval: Approval | None) -> Response:
        if approval is None:
            return RedirectResponse("/admin", 303)
        return RedirectResponse(f"/admin/sessions/{approval.session}#approvals", 303)

    async def approve(request: Request) -> Response:
        await form(request)
        approval_id = int(request.path_params["id"])
        try:
            approval = await manager.approve(approval_id, admin(request))
        except ValueError as e:
            flash(request, str(e), "warn")
            return back_to(store.get_approval(approval_id))
        sent = approval.status == "sent"
        store.audit(
            approval.session, admin(request), f"approve #{approval.id}",
            approval.tool, "sent" if sent else f"failed: {approval.note}",
        )  # fmt: skip
        if sent:
            flash(request, f"Request #{approval.id} approved and sent.")
        else:
            flash(request, f"Approved, but sending failed: {approval.note}", "error")
        return back_to(approval)

    async def reject(request: Request) -> Response:
        data = await form(request)
        approval_id = int(request.path_params["id"])
        note = str(data.get("note", "")).strip()[:1000]
        approval = store.get_approval(approval_id)
        try:
            manager.reject(approval_id, admin(request), note)
        except ValueError as e:
            flash(request, str(e), "warn")
            return back_to(approval)
        if approval is not None:
            store.audit(approval.session, admin(request), f"reject #{approval_id}", note[:200])
        flash(request, f"Request #{approval_id} rejected. Nothing was sent.")
        return back_to(approval)

    async def stats_api(request: Request) -> Response:
        """Live numbers for the open page: pending requests and memory, per session."""
        pending: dict[str, int] = {}
        for a in store.approvals("pending"):
            pending[a.session] = pending.get(a.session, 0) + 1
        sessions = {
            name: {
                "pending": pending.get(name, 0),
                "memory": human(s.memory.current) if s.memory.current else None,
                "peak": human(s.memory.peak) if s.memory.peak else None,
                "processes": s.memory.processes,
                "status": s.health.status.value,
            }
            for name, s in manager.sessions.items()
        }
        service = manager.service_memory.current
        return JSONResponse({
            "pending": sum(pending.values()),
            "sessions": sessions,
            "service_memory": human(service) if service else None,
        })  # fmt: skip

    async def set_approval(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        required = data.get("require_approval") == "on"
        manager.set_require_approval(session.record.name, required)
        store.audit(session.record.name, admin(request), "approval", "on" if required else "off")
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def check(request: Request) -> Response:
        session = session_or_404(request)
        await form(request)
        health = await session.check()
        flash(
            request, f"Sign-in check: {STATUS_TEXT[health.status]}.",
            "ok" if health.status is Status.LOGGED_IN else "warn",
        )  # fmt: skip
        return RedirectResponse(f"/admin/sessions/{session.record.name}", 303)

    async def delete(request: Request) -> Response:
        session = session_or_404(request)
        data = await form(request)
        if data.get("confirm") != session.record.name:
            return detail_page(request, session, 400, "Type the session name to confirm deletion.")
        store.audit(session.record.name, admin(request), "delete")
        await manager.delete(session.record.name)
        flash(request, f"Session {session.record.name} deleted.")
        return RedirectResponse("/admin", 303)

    async def view(request: Request) -> Response:
        session = session_or_404(request)
        return render(
            request, "view.html", nav="sessions", session=session,
            novnc=settings.novnc_dir is not None,
        )  # fmt: skip

    async def vnc(ws: WebSocket) -> None:
        session = manager.get(ws.path_params["name"])
        port = session.vnc_port if session is not None else None
        if session is None or port is None:
            log.warning("live view refused: %s", "no such session" if session is None
                        else f"{session.record.name}'s display is not running")  # fmt: skip
            await ws.close(code=1011)
            return
        subprotocols = ws.scope.get("subprotocols", [])
        await ws.accept(subprotocol="binary" if "binary" in subprotocols else None)
        store.audit(session.record.name, admin(ws), "live-view")  # type: ignore[arg-type]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await ws.close(code=1011)
            return

        async def to_vnc() -> None:
            with contextlib.suppress(WebSocketDisconnect):
                while True:
                    msg = await ws.receive()
                    if msg["type"] == "websocket.disconnect":
                        return
                    data = msg.get("bytes") or (msg.get("text") or "").encode()
                    writer.write(data)
                    await writer.drain()

        async def from_vnc() -> None:
            while data := await reader.read(65536):
                await ws.send_bytes(data)

        tasks = [asyncio.create_task(to_vnc()), asyncio.create_task(from_vnc())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            with contextlib.suppress(Exception):
                await ws.close()

    routes: list[Any] = [
        Route("/admin", index),
        Route("/admin/", index),
        Route("/admin/login", login, methods=["GET", "POST"]),
        Route("/admin/callback", callback),
        Route("/admin/logout", logout, methods=["POST"]),
        Route("/admin/sessions/new", new_session, methods=["GET", "POST"]),
        Route("/admin/sessions/{name}", detail),
        Route("/admin/sessions/{name}/tools", tools, methods=["POST"]),
        Route("/admin/sessions/{name}/tokens", new_token, methods=["POST"]),
        Route("/admin/sessions/{name}/tokens/{id:int}/revoke", revoke_token, methods=["POST"]),
        Route("/admin/sessions/{name}/restart", restart, methods=["POST"]),
        Route("/admin/sessions/{name}/check", check, methods=["POST"]),
        Route("/admin/sessions/{name}/approval", set_approval, methods=["POST"]),
        Route("/admin/approvals", approvals),
        Route("/admin/approvals/{id:int}/approve", approve, methods=["POST"]),
        Route("/admin/approvals/{id:int}/reject", reject, methods=["POST"]),
        Route("/admin/api/stats", stats_api),
        Route("/admin/sessions/{name}/type", type_text, methods=["POST"]),
        Route("/admin/sessions/{name}/start-url", change_start_url, methods=["POST"]),
        Route("/admin/sessions/{name}/username", change_username, methods=["POST"]),
        Route("/admin/sessions/{name}/unlock", unlock_sign_in, methods=["POST"]),
        Route("/admin/sessions/{name}/password", change_password, methods=["POST"]),
        Route("/admin/sessions/{name}/send-to", change_send_to, methods=["POST"]),
        Route("/admin/sessions/{name}/delete", delete, methods=["POST"]),
        Route("/admin/sessions/{name}/view", view),
        WebSocketRoute("/admin/sessions/{name}/vnc", vnc),
        Mount("/admin/static", StaticFiles(directory=str(HERE / "static")), name="static"),
    ]
    if settings.novnc_dir is not None:
        routes.append(Mount("/admin/novnc", StaticFiles(directory=str(settings.novnc_dir))))

    return Starlette(
        routes=routes,
        middleware=[
            Middleware(
                SessionMiddleware,
                secret_key=settings.secret_key,
                session_cookie="bws_admin",
                max_age=SESSION_MAX_AGE_S,
                path="/admin",
                same_site="lax",
                https_only=settings.secure_cookies,
            ),
            Middleware(AdminGuard, settings=settings),
        ],
        exception_handlers={
            _Refused: lambda r, e: Response("Form expired or forged; reload and retry.", 403),
            _NotFound: lambda r, e: Response("Not found", 404),
        },
    )


def _sends(driver: str) -> bool:
    """Whether the driver has tools that write to new addresses."""
    cls = DRIVERS.get(driver)
    return bool(cls and any(s.recipients for s in cls.tools.values()))


def _acts(driver: str) -> bool:
    """Whether a driver has tools that act (send), so approval applies to it."""
    return driver in DRIVERS and any(t.side_effect for t in DRIVERS[driver].tools.values())


def sparkline(stats: MemoryStats, width: int = 300, height: int = 64) -> str:
    """SVG polyline points for a memory history, scaled to the box; "" if too short."""
    points = list(stats.history)
    if len(points) < 2:
        return ""
    t0, t1 = points[0][0], points[-1][0]
    top = max(b for _, b in points) or 1
    span = (t1 - t0) or 1
    return " ".join(
        f"{(t - t0) / span * width:.1f},{height - 3 - b / top * (height - 8):.1f}"
        for t, b in points
    )


# Token lifetimes offered in the UI, in days; "never" means no expiry.
TOKEN_TTLS = {"7": "7 days", "30": "30 days", "90": "90 days", "365": "1 year", "never": "Never"}
DEFAULT_TTL = "90"


def _ttl_days(value: object) -> int | None:
    choice = str(value or DEFAULT_TTL)
    if choice == "never":
        return None
    return int(choice) if choice in TOKEN_TTLS else int(DEFAULT_TTL)


class _Refused(Exception):
    pass


class _NotFound(Exception):
    pass

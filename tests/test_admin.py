import re
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from browser_sessions.app import App
from browser_sessions.sessions import Health, Status
from browser_sessions.store import Store

from .conftest import BASE_URL, PASSWORD, FakeManager, make_settings

pytestmark = pytest.mark.anyio


def csrf_from(html: str) -> str:
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, "no csrf field"
    return m.group(1)


async def login(client: httpx.AsyncClient) -> str:
    page = await client.get("/admin/login")
    resp = await client.post(
        "/admin/login", data={"csrf": csrf_from(page.text), "password": PASSWORD, "next": "/admin"}
    )
    assert resp.status_code == 303, resp.text
    return csrf_from((await client.get("/admin")).text)


async def test_admin_requires_login(client: httpx.AsyncClient) -> None:
    resp = await client.get("/admin/sessions/new")
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/admin/login?next=")
    assert (await client.post("/admin/sessions/new")).status_code == 401


async def test_wrong_password(client: httpx.AsyncClient) -> None:
    page = await client.get("/admin/login")
    resp = await client.post("/admin/login", data={"csrf": csrf_from(page.text), "password": "x"})
    assert resp.status_code == 401


async def test_create_session_shows_token_once(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    resp = await client.post(
        "/admin/sessions/new", data={"csrf": csrf, "name": "mail", "driver": "fake"}
    )
    assert resp.status_code == 200
    token = re.search(r"(bws_[A-Za-z0-9_-]+)", resp.text)
    assert token and app.manager.store.verify_token("mail", token.group(1))
    assert resp.headers["cache-control"] == "no-store"
    assert token.group(1) not in (await client.get("/admin/sessions/mail")).text


async def test_post_without_csrf_is_refused(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    resp = await client.post("/admin/sessions/new", data={"name": "mail", "driver": "fake"})
    assert resp.status_code == 403
    assert app.manager.get("mail") is None


async def test_cross_origin_post_is_refused(client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    resp = await client.post(
        "/admin/sessions/new",
        data={"csrf": csrf, "name": "mail", "driver": "fake"},
        headers={"Origin": "https://evil.test"},
    )
    assert resp.status_code == 403


async def test_delete_needs_confirmation(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    profile = app.settings.data_dir / "profiles" / "mail"
    profile.mkdir(parents=True)
    resp = await client.post("/admin/sessions/mail/delete", data={"csrf": csrf, "confirm": "x"})
    assert resp.status_code == 400 and app.manager.get("mail") is not None
    resp = await client.post("/admin/sessions/mail/delete", data={"csrf": csrf, "confirm": "mail"})
    assert resp.status_code == 303
    assert app.manager.get("mail") is None and not profile.exists()


async def test_tool_switches(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    await client.post("/admin/sessions/mail/tools", data={"csrf": csrf, "tool:echo": "on"})
    record = app.manager.store.get("mail")
    assert record is not None and record.disabled_tools == {"fail", "send", "mail"}


async def test_open_redirect_blocked(client: httpx.AsyncClient) -> None:
    page = await client.get("/admin/login")
    resp = await client.post(
        "/admin/login",
        data={"csrf": csrf_from(page.text), "password": PASSWORD, "next": "//evil.test/admin"},
    )
    assert resp.headers["location"] == "/admin"


def test_live_view_websocket_needs_login(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    app = App(settings, FakeManager(settings, Store(tmp_path / "state.db")))
    assert app.admin is not None
    with TestClient(app.admin, base_url=BASE_URL) as tc:
        with pytest.raises(WebSocketDisconnect):
            with tc.websocket_connect(
                "/admin/sessions/mail/vnc", headers={"Origin": BASE_URL}
            ) as ws:
                ws.receive_bytes()


def test_refused_websocket_says_why(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    settings = make_settings(tmp_path)
    app = App(settings, FakeManager(settings, Store(tmp_path / "state.db")))
    assert app.admin is not None
    with TestClient(app.admin, base_url=BASE_URL) as tc, pytest.raises(WebSocketDisconnect):
        with tc.websocket_connect("/admin/sessions/mail/vnc", headers={"Origin": BASE_URL}):
            pass
    assert "refused: not signed in (cookie headers: 0)" in caplog.text


async def test_admin_disabled_without_sign_in_method(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, BWS_ADMIN_PASSWORD="")
    app = App(settings, FakeManager(settings, Store(tmp_path / "state.db")))
    assert app.admin is None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as c:
        assert (await c.get("/admin")).status_code == 404


def test_auth_off_requires_loopback(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="BWS_HOST=127.0.0.1"):
        make_settings(tmp_path, BWS_ADMIN_AUTH_OFF="true", BWS_HOST="0.0.0.0")


async def test_auth_off_signs_in_as_local(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, BWS_ADMIN_AUTH_OFF="1", BWS_HOST="127.0.0.1")
    app = App(settings, FakeManager(settings, Store(tmp_path / "state.db")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as c:
        page = await c.get("/admin")
        assert page.status_code == 200 and "Sign-in is off" in page.text
        # CSRF still applies to changes.
        assert (await c.post("/admin/sessions/new", data={"name": "x1"})).status_code == 403


def test_novnc_csp_allows_only_its_inline_scripts(tmp_path: Path) -> None:
    import base64
    import hashlib

    from browser_sessions.admin import CSP, novnc_csp

    script = '\n  import UI from "./app/ui.js";\n'
    (tmp_path / "vnc.html").write_text(
        f'<script src="app/x.js"></script><script type="module">{script}</script>'
    )
    digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert novnc_csp(tmp_path) == f"{CSP}; script-src 'self' 'sha256-{digest}'"
    assert novnc_csp(None) == CSP


async def test_type_text_reaches_browser_but_not_audit(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    session, _ = await app.manager.create("mail", "fake", None)
    resp = await client.post("/admin/sessions/mail/type", data={"csrf": csrf, "text": "hunter2!"})
    assert resp.status_code == 200
    assert session.typed == ["hunter2!"]  # type: ignore[attr-defined]
    entry = app.manager.store.audit_log("mail")[0]
    assert entry.action == "type-text" and "hunter2" not in entry.detail
    assert (await client.post("/admin/sessions/mail/type", data={"text": "x"})).status_code == 403


async def test_change_start_url(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    session, _ = await app.manager.create("mail", "fake", None)
    url = "https://sso.school.example/login"
    bad = await client.post(
        "/admin/sessions/mail/start-url", data={"csrf": csrf, "start_url": "http://x.test/"}
    )
    assert bad.status_code == 400
    resp = await client.post(
        "/admin/sessions/mail/start-url", data={"csrf": csrf, "start_url": url}
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/sessions/mail"
    record = app.manager.store.get("mail")
    assert record is not None and record.start_url == url


async def test_the_session_page_has_a_username_field(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    await app.manager.create("mail", "fake", None)
    assert 'name="username"' in (await client.get("/admin/sessions/mail")).text


async def test_change_username(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    resp = await client.post(
        "/admin/sessions/mail/username", data={"csrf": csrf, "username": "  pau.serra  "}
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/admin/sessions/mail"
    assert app.manager.store.get("mail").username == "pau.serra"  # type: ignore[union-attr]
    # The running session sees it at once: the next sign-in check uses it.
    assert app.manager.sessions["mail"].record.username == "pau.serra"
    entry = app.manager.store.audit_log("mail")[0]
    assert entry.action == "username" and entry.detail == "pau.serra"


async def test_an_empty_username_clears_it(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    app.manager.set_username("mail", "pau.serra")
    await client.post("/admin/sessions/mail/username", data={"csrf": csrf, "username": ""})
    assert app.manager.store.get("mail").username == ""  # type: ignore[union-attr]


@pytest.mark.parametrize("bad", ["a\nb", "tab\there", "x" * 201])
async def test_a_username_that_is_not_one_line_is_refused(
    app: App, client: httpx.AsyncClient, bad: str
) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    resp = await client.post("/admin/sessions/mail/username", data={"csrf": csrf, "username": bad})
    assert resp.status_code == 400
    assert app.manager.store.get("mail").username == ""  # type: ignore[union-attr]


async def test_the_username_needs_the_csrf_token(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    await app.manager.create("mail", "fake", None)
    resp = await client.post("/admin/sessions/mail/username", data={"username": "x"})
    assert resp.status_code == 403


async def test_the_username_of_an_unknown_session(client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    resp = await client.post("/admin/sessions/nope/username", data={"csrf": csrf, "username": "x"})
    assert resp.status_code == 404


async def test_approvals_page_approve_and_reject(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    session, _ = await app.manager.create("mail", "fake", None)
    first = await app.manager.request(session, "send", {"to": "teacher", "text": "hola"})
    second = await app.manager.request(session, "send", {"to": "head", "text": "adeu"})
    assert (await client.get("/admin/api/stats")).json()["sessions"]["mail"]["pending"] == 2

    # The old address leads to the session, where its requests are.
    resp = await client.get("/admin/approvals")
    assert resp.headers["location"] == "/admin/sessions/mail#approvals"
    page = await client.get("/admin/sessions/mail")
    assert "to teacher" in page.text and "Approve and send" in page.text
    assert "Waiting for your approval" in (await client.get("/admin")).text

    resp = await client.post(f"/admin/approvals/{first.id}/approve", data={"csrf": csrf})
    assert resp.status_code == 303
    assert app.manager.store.get_approval(first.id).status == "sent"  # type: ignore[union-attr]
    resp = await client.post(
        f"/admin/approvals/{second.id}/reject", data={"csrf": csrf, "note": "Too short"}
    )
    rejected = app.manager.store.get_approval(second.id)
    assert rejected is not None and rejected.status == "rejected" and rejected.note == "Too short"
    assert (await client.get("/admin/api/stats")).json()["pending"] == 0

    # Deciding twice is refused, not repeated.
    await client.post(f"/admin/approvals/{first.id}/approve", data={"csrf": csrf})
    assert "already decided" in (await client.get("/admin/sessions/mail")).text
    assert [e.action for e in app.manager.store.audit_log("mail")][:2] == [
        f"reject #{second.id}",
        f"approve #{first.id}",
    ]


async def test_approval_switch(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    await client.post("/admin/sessions/mail/approval", data={"csrf": csrf})
    record = app.manager.store.get("mail")
    assert record is not None and not record.require_approval
    await client.post(
        "/admin/sessions/mail/approval", data={"csrf": csrf, "require_approval": "on"}
    )
    record = app.manager.store.get("mail")
    assert record is not None and record.require_approval


async def test_token_management(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    _, first = await app.manager.create("mail", "fake", None)
    resp = await client.post(
        "/admin/sessions/mail/tokens",
        data={"csrf": csrf, "label": "Paperclip", "ttl_days": "30", "revoke_others": "on"},
    )
    assert resp.status_code == 200 and "New token: Paperclip" in resp.text
    new = re.search(r"(bws_[A-Za-z0-9_-]+)", resp.text)
    assert new and app.manager.store.verify_token("mail", new.group(1))
    assert app.manager.store.verify_token("mail", first) is None  # revoked by the option

    page = (await client.get("/admin/sessions/mail")).text
    assert "Paperclip" in page and "Revoked" in page and new.group(1) not in page

    info = next(t for t in app.manager.store.tokens("mail") if t.active)
    assert info.expires_at is not None
    await client.post(f"/admin/sessions/mail/tokens/{info.id}/revoke", data={"csrf": csrf})
    assert app.manager.store.verify_token("mail", new.group(1)) is None


async def test_live_view_socket_path_is_covered_by_the_cookie(tmp_path: Path) -> None:
    # noVNC builds the socket URL as "/" + path. A path starting with "/" gives
    # //admin/..., which the browser doesn't send the /admin-scoped cookie to.
    novnc = tmp_path / "novnc"
    novnc.mkdir()
    (novnc / "vnc.html").write_text("<html></html>")
    settings = make_settings(tmp_path, BWS_NOVNC_DIR=str(novnc))
    manager = FakeManager(settings, Store(tmp_path / "state.db"))
    app = App(settings, manager)
    await manager.create("mail", "fake", None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        await login(client)
        page = (await client.get("/admin/sessions/mail/view")).text
    assert "vnc.html?path=admin/sessions/mail/vnc&amp;" in page


async def test_owner_sets_who_new_emails_may_go_to(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    assert "New emails may go to" in (await client.get("/admin/sessions/mail")).text
    resp = await client.post(
        "/admin/sessions/mail/send-to",
        data={"csrf": csrf, "send_to": "@School.cat\nmum@home.example"},
    )
    assert resp.status_code == 303
    record = app.manager.store.get("mail")
    assert record is not None and record.send_to == ("@school.cat", "mum@home.example")
    assert app.manager.sessions["mail"].record.send_to == record.send_to
    resp = await client.post("/admin/sessions/mail/send-to", data={"csrf": csrf, "send_to": "nope"})
    assert resp.status_code == 400 and "not an address" in resp.text
    assert app.manager.store.audit_log("mail")[0].action == "send-to"


async def test_new_email_approval_shows_recipients(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    session, _ = await app.manager.create("mail", "fake", None)
    app.manager.set_send_to("mail", ["*"])
    await app.manager.request(session, "mail", {"to": ["teacher@school.cat"], "text": "hi"})
    page = (await client.get("/admin/sessions/mail")).text
    assert "New email waiting for you" in page and "teacher@school.cat" in page


async def test_a_locked_sign_in_shows_and_the_owner_can_unlock_it(
    app: App, client: httpx.AsyncClient
) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    app.manager.set_sign_in_failures("mail", 2)
    app.manager.sessions["mail"].health = Health(Status.SIGN_IN_LOCKED)
    page = (await client.get("/admin/sessions/mail")).text
    assert "Automatic sign-in stopped" in page and "/admin/sessions/mail/unlock" in page
    resp = await client.post("/admin/sessions/mail/unlock", data={"csrf": csrf})
    assert resp.status_code == 303
    assert app.manager.store.get("mail").sign_in_failures == 0  # type: ignore[union-attr]
    assert app.manager.sessions["mail"].record.sign_in_failures == 0
    assert app.manager.store.audit_log("mail")[0].action == "unlock sign-in"


async def test_unlock_needs_the_csrf_token(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    await app.manager.create("mail", "fake", None)
    app.manager.set_sign_in_failures("mail", 2)
    resp = await client.post("/admin/sessions/mail/unlock", data={"csrf": "wrong"})
    assert resp.status_code in (400, 403)
    assert app.manager.store.get("mail").sign_in_failures == 2  # type: ignore[union-attr]


async def test_without_a_master_key_the_password_cannot_be_saved(
    app: App, client: httpx.AsyncClient
) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    assert "BWS_MASTER_KEY" in (await client.get("/admin/sessions/mail")).text
    resp = await client.post("/admin/sessions/mail/password", data={"csrf": csrf, "password": "x"})
    assert resp.status_code == 400
    assert app.manager.store.get("mail").sealed_password == ""  # type: ignore[union-attr]

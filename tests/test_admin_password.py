"""The owner types the site password on the session page. The service keeps it sealed in
the database and never shows it again."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import httpx
import pytest

from browser_sessions.app import App
from browser_sessions.config import Settings
from browser_sessions.secret_box import SecretBox
from browser_sessions.sessions import session_password
from tests.conftest import make_settings
from tests.test_admin import login

pytestmark = pytest.mark.anyio

KEY = os.urandom(32)
SECRET = "correct-password-#1"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, BWS_MASTER_KEY=base64.b64encode(KEY).decode())


async def test_the_owner_sets_a_password_and_it_is_stored_sealed(
    app: App, client: httpx.AsyncClient
) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    app.manager.set_sign_in_failures("mail", 2)
    resp = await client.post(
        "/admin/sessions/mail/password", data={"csrf": csrf, "password": SECRET}
    )
    assert resp.status_code == 303
    record = app.manager.store.get("mail")
    assert record is not None and record.sealed_password
    assert SECRET not in record.sealed_password
    assert session_password(record, SecretBox(KEY)) == SECRET
    assert app.manager.sessions["mail"].record.sealed_password == record.sealed_password
    assert record.sign_in_failures == 0  # a new password is the human fix of a lock
    entry = app.manager.store.audit_log("mail")[0]
    assert entry.action == "password" and SECRET not in entry.detail
    page = (await client.get("/admin/sessions/mail")).text
    assert SECRET not in page and "A password is set" in page


async def test_the_owner_removes_the_password(app: App, client: httpx.AsyncClient) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    await client.post("/admin/sessions/mail/password", data={"csrf": csrf, "password": SECRET})
    app.manager.set_sign_in_failures("mail", 2)
    await client.post("/admin/sessions/mail/password", data={"csrf": csrf, "remove": "1"})
    record = app.manager.store.get("mail")
    assert record is not None and record.sealed_password == "" and record.sign_in_failures == 0
    assert app.manager.store.audit_log("mail")[0].detail == "removed"


@pytest.mark.parametrize("bad", ["", "two\nlines", "x" * 501])
async def test_a_bad_password_is_refused(app: App, client: httpx.AsyncClient, bad: str) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    resp = await client.post("/admin/sessions/mail/password", data={"csrf": csrf, "password": bad})
    assert resp.status_code == 400
    assert app.manager.store.get("mail").sealed_password == ""  # type: ignore[union-attr]


async def test_the_password_needs_the_csrf_token(app: App, client: httpx.AsyncClient) -> None:
    await login(client)
    await app.manager.create("mail", "fake", None)
    resp = await client.post(
        "/admin/sessions/mail/password", data={"csrf": "x", "password": SECRET}
    )
    assert resp.status_code in (400, 403)
    assert app.manager.store.get("mail").sealed_password == ""  # type: ignore[union-attr]


async def test_a_password_of_a_deleted_session_does_not_open_for_a_new_one(
    app: App, client: httpx.AsyncClient
) -> None:
    csrf = await login(client)
    await app.manager.create("mail", "fake", None)
    await client.post("/admin/sessions/mail/password", data={"csrf": csrf, "password": SECRET})
    sealed = app.manager.store.get("mail").sealed_password  # type: ignore[union-attr]
    await app.manager.delete("mail")
    await app.manager.create("mail", "fake", None)
    app.manager.store.set_sealed_password("mail", sealed)  # a row copied from the old one
    record = app.manager.store.get("mail")
    assert record is not None and session_password(record, SecretBox(KEY)) == ""

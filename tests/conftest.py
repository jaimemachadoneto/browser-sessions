from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import Error as PlaywrightError

from browser_sessions import drivers as drivers_pkg
from browser_sessions.app import App
from browser_sessions.config import Settings
from browser_sessions.display import display_env
from browser_sessions.drivers.base import Driver, FileDownload, LoginState, ToolError, tool
from browser_sessions.resources import MemoryStats
from browser_sessions.sessions import Health, SessionManager, Status, validate_tool_call
from browser_sessions.store import SessionRecord, Store

BASE_URL = "http://localhost:8080"
PASSWORD = "correct horse battery staple"


class FakeDriver(Driver):
    name = "fake"
    title = "Fake"
    description = "Test driver"
    default_start_url = "https://example.test/"

    async def login_state(self, page: Page) -> LoginState:
        return LoginState.LOGGED_IN

    @tool("echo", "Echo text back.", {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
        "additionalProperties": False,
    })  # fmt: skip
    async def echo(self, page: Page, args: dict[str, Any]) -> str:
        return f"echo: {args['text']}"

    @tool("fail", "Always fails.", {"type": "object", "properties": {}})
    async def fail(self, page: Page, args: dict[str, Any]) -> str:
        raise ToolError("nope")

    @tool("send", "Sends text.", {
        "type": "object",
        "properties": {"to": {"type": "string"}, "text": {"type": "string"}},
        "required": ["to", "text"],
        "additionalProperties": False,
    }, side_effect=True)  # fmt: skip
    async def send(self, page: Page, args: dict[str, Any]) -> str:
        if args["to"] == "nobody":
            raise ToolError("no such recipient")
        return f"sent to {args['to']}"

    @tool("mail", "Sends a new email.", {
        "type": "object",
        "properties": {
            "to": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "text": {"type": "string"},
        },
        "required": ["to", "text"],
        "additionalProperties": False,
    }, side_effect=True, recipients="to")  # fmt: skip
    async def mail(self, page: Page, args: dict[str, Any]) -> str:
        return f"mailed {', '.join(args['to'])}"

    # Where the recipient was "seen", and what the manager handed back before sending.
    def place(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"seen_in": f"contacts of {args.get('to')}"}

    def remember(self, tool_name: str, args: dict[str, Any], place: dict[str, Any]) -> None:
        self.remembered = place


class FakeSession:
    """A session without a browser: runs the driver's handlers with page=None."""

    def __init__(self, record: SessionRecord) -> None:
        self.record = record
        self.driver = drivers_pkg.DRIVERS[record.driver]()
        self.health = Health(Status.LOGGED_IN)
        self.memory = MemoryStats()
        self.started = False
        self.typed: list[str] = []

    @property
    def vnc_port(self) -> int | None:
        return None

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.started = False

    async def check(self) -> Health:
        return self.health

    async def type_text(self, text: str) -> None:
        self.typed.append(text)

    def sample(self) -> None:
        self.memory.record(100 << 20, 3)

    async def run_tool(self, name: str, args: dict[str, Any]) -> str | FileDownload:
        validate_tool_call(self.driver, self.record, name, args)
        return await self.driver.call(None, name, args)  # type: ignore[arg-type]

    async def describe(self, name: str, args: dict[str, Any]) -> str:
        validate_tool_call(self.driver, self.record, name, args)
        return f"to {args.get('to')}"


class FakeManager(SessionManager):
    async def start(self) -> None:
        self.fail_interrupted()
        for record in self.store.list():
            await self._start_session(record)

    async def stop(self) -> None:
        self.sessions.clear()

    def _make(self, record: SessionRecord) -> FakeSession:  # type: ignore[override]
        return FakeSession(record)


@pytest.fixture(autouse=True)
def fake_driver(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setitem(drivers_pkg.DRIVERS, "fake", FakeDriver)
    yield


def make_settings(tmp_path: Path, **overrides: str) -> Settings:
    env = {
        "BWS_DATA_DIR": str(tmp_path),
        "BWS_PUBLIC_URL": BASE_URL,
        "BWS_SECRET_KEY": "x" * 40,
        "BWS_ADMIN_PASSWORD": PASSWORD,
        **overrides,
    }
    return Settings.from_env(env)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
async def app(settings: Settings) -> AsyncIterator[App]:
    manager = FakeManager(settings, Store(settings.data_dir / "state.db"))
    application = App(settings, manager)
    await manager.start()
    async with application.router.run():
        yield application
    await manager.stop()


@pytest.fixture
async def client(app: App) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE_URL) as c:
        yield c


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def browser() -> AsyncIterator[Browser]:
    """A headless Chromium. Skipped when it can't start, unless BWS_REQUIRE_BROWSER
    is set (CI sets it)."""
    async with async_playwright() as pw:
        try:
            chromium = await pw.chromium.launch(env=dict(display_env("")))
        except PlaywrightError as e:
            if os.environ.get("BWS_REQUIRE_BROWSER"):
                raise
            pytest.skip(f"Chromium is not available: {e}")
        yield chromium
        await chromium.close()

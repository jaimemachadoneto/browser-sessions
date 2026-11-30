"""Browser sessions: one persistent Chromium profile, one display, one driver each."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import random
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import jsonschema
from playwright.async_api import BrowserContext, Page, Playwright, async_playwright

from . import resources
from .config import Settings
from .display import HEIGHT, WIDTH, VirtualDisplay, display_env
from .drivers import DRIVERS, Driver, LoginRequired, LoginState, ToolError
from .drivers.base import FileDownload
from .resources import MemoryStats
from .secret_box import SecretBox, SecretError
from .store import Approval, SessionRecord, Store

log = logging.getLogger(__name__)

TOOL_TIMEOUT_S = 120
INTERRUPTED_NOTE = (
    "The service restarted while sending it, so it may or may not have gone out. "
    "Do not send it again; ask the owner to check first."
)
DISPLAY_BASE = 100

# An address, or "@domain" for everyone there. No separators or brackets: one
# entry is one recipient, so a value can never smuggle in a second address.
_ADDRESS = r"[^@\s;,<>\"'()\[\]]+@[^@\s;,<>\"'()\[\]]+\.[^@\s;,<>\"'()\[\]]+"
ADDRESS_RE = re.compile(rf"^{_ADDRESS}$")
SEND_TO_ENTRY_RE = re.compile(rf"^(\*|@[^@\s;,<>\"'()\[\]]+\.[^@\s;,<>\"'()\[\]]+|{_ADDRESS})$")
MAX_SEND_TO = 100


def parse_send_to(text: str) -> list[str]:
    """The "may send to" list from what the owner typed: entries separated by
    lines, commas or spaces. Raises ValueError naming the first bad entry."""
    entries: list[str] = []
    for raw in re.split(r"[\s,;]+", text.strip().lower()):
        if not raw:
            continue
        if not SEND_TO_ENTRY_RE.match(raw):
            raise ValueError(f"{raw!r} is not an address, an @domain or *")
        if raw not in entries:
            entries.append(raw)
    if len(entries) > MAX_SEND_TO:
        raise ValueError(f"At most {MAX_SEND_TO} entries")
    return entries


def may_send_to(address: str, allowed: tuple[str, ...] | list[str]) -> bool:
    address = address.strip().lower()
    if not ADDRESS_RE.match(address):
        return False
    return any(
        entry == "*" or entry == address or (entry.startswith("@") and address.endswith(entry))
        for entry in allowed
    )


def restore_last_session(profile_dir: Path) -> None:
    """Make Chromium reopen its last session. This keeps the session cookies.

    Some sites, such as Educamos, keep the sign-in only in session cookies. These
    cookies end when the browser closes. Without this change, each restart of the service
    signs the owner out. The cookies stay on the volume, like all the other cookies.
    """
    prefs_file = profile_dir / "Default" / "Preferences"
    prefs_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        prefs = json.loads(prefs_file.read_text())
    except FileNotFoundError:
        prefs = {}
    except ValueError:
        # The other settings of the profile are lost. Write this in the log.
        log.warning("%s: Preferences is not valid JSON, so it starts again", profile_dir.name)
        prefs = {}
    if not isinstance(prefs, dict):
        prefs = {}
    prefs.setdefault("session", {})["restore_on_startup"] = 1
    # A crash during a write must not leave half a file: write a copy, then swap it in.
    tmp = prefs_file.with_name("Preferences.tmp")
    tmp.unlink(missing_ok=True)
    # 0600 from the start, and never through a link that someone put there.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(prefs))
    os.replace(tmp, prefs_file)


# Two failed automatic sign-ins, then the service stops until the owner unlocks it: more
# tries can lock the account on the site.
MAX_SIGN_IN_TRIES = 2
SIGN_IN_TIMEOUT_S = 90


def secret_context(record: SessionRecord) -> str:
    """What a sealed password of a session is tied to: a new session with the name of a
    deleted session does not open the password of the deleted session."""
    return f"{record.name}@{record.created_at!r}"


def session_password(record: SessionRecord, box: SecretBox | None) -> str:
    """The site password of a session, or "" if it has none or it does not open."""
    if not record.sealed_password or box is None:
        return ""
    try:
        return box.open(record.sealed_password, secret_context(record))
    except SecretError:
        log.error("%s: the saved password does not open with the master key", record.name)
        return ""


@dataclass(frozen=True)
class LoginCheck:
    state: LoginState
    # None: the service did not try to sign in. True or False: it tried, and it worked or not.
    signed_in: bool | None = None


async def login_check(
    driver: Driver,
    page: Any,
    session: str,
    username: str,
    password: str = "",
    locked: bool = False,
    count_try: Callable[[], None] = lambda: None,
) -> LoginCheck:
    """Return the sign-in state of a session. When a sign-in is needed, sign in with the
    password, one time. With no password, or when locked, only type the username in the
    form: then the owner types the password.

    The driver calls count_try just before it sends the password. So a try counts even
    when an error or a cancellation comes after it: the lock must hold."""
    state = await asyncio.wait_for(driver.login_state(page), 30)
    if state is not LoginState.LOGIN_REQUIRED or not username:
        return LoginCheck(state)
    if password and driver.can_sign_in and not locked:
        tried = False

        def counted() -> None:
            nonlocal tried
            count_try()
            tried = True

        try:
            await asyncio.wait_for(
                driver.sign_in(page, username, password, counted), SIGN_IN_TIMEOUT_S
            )
        except Exception as e:  # noqa: BLE001 - the state after the try tells the result
            # Only our own messages: the error of a browser call can hold the typed password.
            reason = str(e) if isinstance(e, ToolError) else type(e).__name__
            log.warning("%s: the automatic sign-in failed: %s", session, reason)
        state = await asyncio.wait_for(driver.login_state(page), 30)
        log.info("%s: automatic sign-in %s", session, state.value)
        return LoginCheck(state, signed_in=(state is LoginState.LOGGED_IN) if tried else None)
    try:
        await asyncio.wait_for(driver.prefill_login(page, username), 15)
    except Exception as e:  # noqa: BLE001 - a failed fill must not hide the state
        log.warning("%s: could not type the username in the sign-in form: %s", session, e)
    return LoginCheck(state)


class Status(StrEnum):
    STARTING = "starting"
    LOGGED_IN = "logged_in"
    LOGIN_REQUIRED = "login_required"
    SIGN_IN_LOCKED = "sign_in_locked"
    UNRESPONSIVE = "unresponsive"
    DOWN = "down"


def sign_in_status(check: LoginCheck, failures: int) -> tuple[Status, int]:
    """Return the status of the session and its count of failed tries. The tries are
    counted before they start (login_check). A signed-in session clears the count: also
    when a person signed in, in the live view."""
    if check.state is LoginState.LOGGED_IN:
        return Status.LOGGED_IN, 0
    if check.state is LoginState.UNKNOWN:
        return Status.UNRESPONSIVE, failures
    if failures >= MAX_SIGN_IN_TRIES:
        return Status.SIGN_IN_LOCKED, failures
    return Status.LOGIN_REQUIRED, failures


@dataclass
class Health:
    status: Status = Status.STARTING
    checked_at: float | None = None
    error: str | None = None
    last_used_at: float | None = None


def validate_tool_call(
    driver: Driver, record: SessionRecord, name: str, args: dict[str, Any]
) -> None:
    """A disabled tool is indistinguishable from one that doesn't exist."""
    spec = driver.tools.get(name)
    if spec is None or name in record.disabled_tools:
        raise ToolError(f"Unknown tool: {name}")
    try:
        jsonschema.validate(args, spec.input_schema)
    except jsonschema.ValidationError as e:
        raise ToolError(f"Invalid arguments: {e.message}") from e
    if spec.recipients is not None:
        if not record.send_to:
            raise ToolError(
                "This session may not send new emails to anyone yet. Ask the owner to add "
                "recipients in the browser-sessions admin page."
            )
        refused = [a for a in args.get(spec.recipients, []) if not may_send_to(a, record.send_to)]
        if refused:
            raise ToolError(
                f"Not allowed to send to {', '.join(refused)}. Only the owner can allow new "
                "recipients, in the browser-sessions admin page. Do not try other addresses."
            )


class Session(Protocol):
    """What the router and admin UI need; lets tests use a fake without a browser."""

    record: SessionRecord
    health: Health
    driver: Driver
    memory: MemoryStats

    @property
    def vnc_port(self) -> int | None: ...
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def check(self) -> Health: ...
    async def run_tool(self, name: str, args: dict[str, Any]) -> str | FileDownload: ...
    async def describe(self, name: str, args: dict[str, Any]) -> str: ...
    async def type_text(self, text: str) -> None: ...
    def sample(self) -> None: ...


class BrowserSession:
    def __init__(
        self,
        record: SessionRecord,
        settings: Settings,
        playwright: Playwright,
        display_number: int,
        count_try: Callable[[str], None],
        reset_failures: Callable[[str], None],
    ) -> None:
        self.record = record
        # The manager keeps the count in the database: an increment there is one update,
        # so an unlock during a sign-in is not lost.
        self._count_try = count_try
        self._reset_failures = reset_failures
        self._box = SecretBox(settings.master_key) if settings.master_key else None
        self.settings = settings
        self.driver = DRIVERS[record.driver]()
        self.health = Health()
        self._pw = playwright
        self._display = VirtualDisplay(display_number)
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._lock = asyncio.Lock()
        self._health_task: asyncio.Task[None] | None = None
        self.memory = MemoryStats()

    def sample(self) -> None:
        """Record this session's memory: its display processes and its Chromium,
        found by the profile directory on its command line, with all their children."""
        if not resources.available():
            return
        roots = self._display.pids + resources.find_by_cmdline(
            f"--user-data-dir={self.profile_dir}"
        )
        self.memory.record(*resources.measure(roots))

    @property
    def profile_dir(self) -> Path:
        return self.settings.data_dir / "profiles" / self.record.name

    @property
    def display_number(self) -> int:
        return self._display.number

    @property
    def vnc_port(self) -> int | None:
        return self._display.vnc_port if self._display.alive else None

    async def start(self) -> None:
        async with self._lock:
            await self._launch()
        self._health_task = asyncio.create_task(self._health_loop(), name=f"health:{self.name}")

    @property
    def name(self) -> str:
        return self.record.name

    async def _launch(self) -> None:
        self.health = Health(status=Status.STARTING)
        if not self._display.alive:
            await self._display.stop()
            await self._display.start()
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        # Chromium refuses a profile whose previous owner didn't exit cleanly
        # (container restarts) while the lock still points at a dead process.
        for lock in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            with contextlib.suppress(FileNotFoundError):
                (self.profile_dir / lock).unlink()
        restore_last_session(self.profile_dir)
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=False,
            no_viewport=True,
            env=dict[str, str | float | bool](display_env(self._display.name)),
            locale=self.settings.locale,
            timezone_id=self.settings.timezone,
            chromium_sandbox=self.settings.chromium_sandbox,
            args=[
                "--window-position=0,0",
                f"--window-size={WIDTH},{HEIGHT}",
                # Restarts are routine here; don't greet the live view with popups.
                "--hide-crash-restore-bubble",
                "--disable-features=Translate",
            ],
        )
        self._context.on("close", lambda _: self._on_closed())
        self._page = (
            self._context.pages[0] if self._context.pages else await self._context.new_page()
        )
        try:
            await self._page.goto(self.record.start_url, wait_until="domcontentloaded")
        except Exception as e:  # noqa: BLE001 - the health check reports it
            log.warning("%s: start page failed: %s", self.name, e)
        log.info("%s: browser up on display %s", self.name, self._display.name)

    def _on_closed(self) -> None:
        # Someone closed the window in the live view, or Chromium crashed.
        self._context = None
        self._page = None
        self.health = Health(status=Status.DOWN, checked_at=time.time(), error="browser closed")

    async def stop(self) -> None:
        if self._health_task:
            self._health_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._health_task
            self._health_task = None
        async with self._lock:
            if self._context is not None:
                with contextlib.suppress(Exception):
                    await self._context.close()
            self._context = None
            self._page = None
            await self._display.stop()
        self.health = Health(status=Status.DOWN, checked_at=time.time())

    async def _ensure_running(self) -> Page:
        """The tab the driver should work in, relaunching the browser only if it's gone."""
        open_pages = [p for p in self._context.pages if not p.is_closed()] if self._context else []
        if not open_pages:
            if self._context is not None:
                with contextlib.suppress(Exception):
                    await self._context.close()
            await self._launch()
            assert self._page is not None
            return self._page
        # Sites open what matters in new tabs (a portal opening the mailbox), and
        # the admin may close tabs in the live view: follow the driver's choice.
        current = self._page if self._page in open_pages else open_pages[-1]
        self._page = self.driver.pick_page(open_pages, current)
        return self._page

    async def check(self) -> Health:
        """Look at the page without changing it; relaunch only if the browser is gone."""
        async with self._lock:
            return await self._check_locked()

    async def _check_locked(self) -> Health:
        try:
            page = await self._ensure_running()
            check = await login_check(
                self.driver, page, self.name, self.record.username,
                session_password(self.record, self._box),
                locked=self.record.sign_in_failures >= MAX_SIGN_IN_TRIES,
                count_try=lambda: self._count_try(self.name),
            )  # fmt: skip
        except Exception as e:  # noqa: BLE001
            self.health = Health(Status.UNRESPONSIVE, time.time(), str(e)[:300])
            return self.health
        failures = self.record.sign_in_failures  # after the try, if one was counted
        status, new_failures = sign_in_status(check, failures)
        if new_failures != failures:
            self._reset_failures(self.name)
        if status is Status.SIGN_IN_LOCKED and check.signed_in is False:
            log.warning("%s: automatic sign-in stopped after %d tries", self.name, failures)
        self.health = Health(status, time.time(), None, self.health.last_used_at)
        return self.health

    async def _health_loop(self) -> None:
        # First look soon after start, then at a random point in the window,
        # so the checks never form a regular pattern.
        await asyncio.sleep(random.uniform(10, 30))  # noqa: S311
        while True:
            try:
                health = await self.check()
                if health.status is Status.UNRESPONSIVE:
                    await asyncio.sleep(random.uniform(0, 600))  # noqa: S311
                    await self._recover()
            except Exception as e:  # noqa: BLE001 - keep the loop alive; the UI shows it
                log.exception("%s: health check failed", self.name)
                self.health = Health(Status.DOWN, time.time(), str(e)[:300])
            low = self.settings.health_min_minutes * 60
            high = self.settings.health_max_minutes * 60
            await asyncio.sleep(random.uniform(low, high))  # noqa: S311

    async def _recover(self) -> None:
        async with self._lock:
            if self._page is None or self._page.is_closed():
                await self._ensure_running()
                return
            log.info("%s: page unresponsive, reloading", self.name)
            try:
                await self._page.reload(wait_until="domcontentloaded", timeout=60_000)
            except Exception:  # noqa: BLE001
                log.warning("%s: reload failed, relaunching browser", self.name)
                with contextlib.suppress(Exception):
                    if self._context is not None:
                        await self._context.close()
                await self._launch()
            await self._check_locked()

    async def type_text(self, text: str) -> None:
        """Type at the virtual keyboard: lands wherever the cursor is, the address bar
        included. The live view's paste (Ctrl+V and the paste box) ends up here."""
        async with self._lock:
            await self._ensure_running()
            await self._display.paste_text(text)

    async def describe(self, name: str, args: dict[str, Any]) -> str:
        """The approver's view of an action, checked against the live page."""
        validate_tool_call(self.driver, self.record, name, args)
        async with self._lock:
            page = await self._ensure_running()
            try:
                return await asyncio.wait_for(
                    self.driver.describe(page, name, args), TOOL_TIMEOUT_S
                )
            except TimeoutError as e:
                raise ToolError("The browser took too long. Try again later.") from e

    async def run_tool(self, name: str, args: dict[str, Any]) -> str | FileDownload:
        validate_tool_call(self.driver, self.record, name, args)
        async with self._lock:
            page = await self._ensure_running()
            self.health.last_used_at = time.time()
            try:
                try:
                    return await asyncio.wait_for(
                        self.driver.call(page, name, args), TOOL_TIMEOUT_S
                    )
                except LoginRequired:
                    # The site signed out since the last health check (it does after some
                    # idle time). Sign in now, then do the call again, one time.
                    if (await self._check_locked()).status is not Status.LOGGED_IN:
                        raise
                    page = await self._ensure_running()
                    return await asyncio.wait_for(
                        self.driver.call(page, name, args), TOOL_TIMEOUT_S
                    )
            except TimeoutError as e:
                raise ToolError("The browser took too long. Try again later.") from e


class SessionManager:
    def __init__(self, settings: Settings, store: Store) -> None:
        self.settings = settings
        self.store = store
        self.sessions: dict[str, Session] = {}
        self._pw_cm: Any = None
        self._pw: Playwright | None = None
        self._sampler: asyncio.Task[None] | None = None
        self.service_memory = MemoryStats()

    async def start(self) -> None:
        self.fail_interrupted()
        self._pw_cm = async_playwright()
        self._pw = await self._pw_cm.start()
        for record in self.store.list():
            if record.driver not in DRIVERS:
                log.error("%s: unknown driver %r, not started", record.name, record.driver)
                continue
            await self._start_session(record)
        self.start_sampling()

    def fail_interrupted(self) -> None:
        """Settle approvals whose sending was cut off by a restart: nobody can tell
        whether they went out, so the agent must not simply send them again."""
        for approval in self.store.fail_interrupted(INTERRUPTED_NOTE):
            log.warning("%s: %s #%d interrupted by a restart", approval.session,
                        approval.tool, approval.id)  # fmt: skip
            self.store.audit(
                approval.session, "system", f"approve #{approval.id}", approval.tool,
                "failed: interrupted by a restart",
            )  # fmt: skip

    def start_sampling(self) -> None:
        self._sampler = asyncio.create_task(self._sample_loop(), name="memory-sampler")

    async def _sample_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.sample)
            except Exception:  # noqa: BLE001 - monitoring must never take the service down
                log.exception("memory sampling failed")
            await asyncio.sleep(resources.INTERVAL_S)

    def sample(self) -> None:
        """Every session's memory, and the service's total (itself plus sessions)."""
        total = resources.own_memory() if resources.available() else 0
        processes = 1
        for session in list(self.sessions.values()):
            session.sample()
            total += session.memory.current
            processes += session.memory.processes
        self.service_memory.record(total, processes)

    async def stop(self) -> None:
        if self._sampler is not None:
            self._sampler.cancel()
        for session in list(self.sessions.values()):
            await session.stop()
        self.sessions.clear()
        if self._pw_cm is not None:
            await self._pw_cm.__aexit__(None, None, None)
            self._pw = None

    def _free_display(self) -> int:
        used = {s.display_number for s in self.sessions.values() if isinstance(s, BrowserSession)}
        n = DISPLAY_BASE
        while n in used:
            n += 1
        return n

    def _make(self, record: SessionRecord) -> Session:
        assert self._pw is not None, "SessionManager.start() first"
        return BrowserSession(
            record, self.settings, self._pw, self._free_display(),
            self.count_sign_in_try, lambda name: self.set_sign_in_failures(name, 0),
        )  # fmt: skip

    async def _start_session(self, record: SessionRecord) -> Session:
        session = self._make(record)
        self.sessions[record.name] = session
        try:
            await session.start()
        except Exception as e:  # noqa: BLE001 - keep the service up; the UI shows it
            log.exception("%s: failed to start", record.name)
            session.health = Health(Status.DOWN, time.time(), str(e)[:300])
        return session

    def get(self, name: str) -> Session | None:
        return self.sessions.get(name)

    async def create(
        self, name: str, driver: str, start_url: str | None, ttl_days: int | None = None
    ) -> tuple[Session, str]:
        if driver not in DRIVERS:
            raise ValueError(f"Unknown driver: {driver}")
        record, token = self.store.create(
            name, driver, start_url or DRIVERS[driver].default_start_url, ttl_days
        )
        session = await self._start_session(record)
        return session, token

    async def delete(self, name: str) -> None:
        session = self.sessions.pop(name, None)
        if session is not None:
            await session.stop()
        self.store.delete(name)
        self.store.delete_session_approvals(name)
        # The profile holds the site's cookies: deleting the session must remove them.
        shutil.rmtree(self.settings.data_dir / "profiles" / name, ignore_errors=True)

    async def restart(self, name: str) -> None:
        session = self.sessions.get(name)
        if session is not None:
            await session.stop()
            self.sessions.pop(name, None)
        record = self.store.get(name)
        if record is not None:
            await self._start_session(record)

    def set_start_url(self, name: str, url: str) -> None:
        """Save where the session's browser starts. Used on its next (re)start; the
        page open now is left alone."""
        self.store.set_start_url(name, url)
        record = self.store.get(name)
        session = self.sessions.get(name)
        if record is not None and session is not None:
            session.record = record

    def set_disabled_tools(self, name: str, disabled: set[str]) -> None:
        self.store.set_disabled_tools(name, disabled)
        record = self.store.get(name)
        session = self.sessions.get(name)
        if record is not None and session is not None:
            session.record = record

    # --- approvals -----------------------------------------------------------

    def _refresh(self, name: str) -> None:
        record = self.store.get(name)
        session = self.sessions.get(name)
        if record is not None and session is not None:
            session.record = record

    def set_username(self, name: str, username: str) -> None:
        self.store.set_username(name, username)
        self._refresh(name)

    def set_password(self, name: str, password: str) -> None:
        """Seal and save the site password ("" removes it). A new password clears a lock."""
        record = self.store.get(name)
        if record is None:
            raise ValueError("No such session")
        sealed = ""
        if password:
            if self.settings.master_key is None:
                raise ValueError("No master key (BWS_MASTER_KEY): the service cannot save it")
            sealed = SecretBox(self.settings.master_key).seal(password, secret_context(record))
        self.store.set_sealed_password(name, sealed)
        self.store.set_sign_in_failures(name, 0)
        self._refresh(name)

    def count_sign_in_try(self, name: str) -> None:
        self.store.add_sign_in_failure(name)
        self._refresh(name)

    def set_sign_in_failures(self, name: str, failures: int) -> None:
        self.store.set_sign_in_failures(name, failures)
        self._refresh(name)

    def set_send_to(self, name: str, entries: list[str]) -> None:
        self.store.set_send_to(name, entries)
        self._refresh(name)

    def set_require_approval(self, name: str, required: bool) -> None:
        self.store.set_require_approval(name, required)
        self._refresh(name)

    def needs_approval(self, session: Session, tool_name: str) -> bool:
        spec = session.driver.tools.get(tool_name)
        return bool(spec and spec.side_effect and session.record.require_approval)

    async def request(self, session: Session, tool_name: str, args: dict[str, Any]) -> Approval:
        """Queue an acting tool call. The driver checks it can be carried out (the
        message exists, ...) and describes it for the approver; nothing is sent."""
        context = await session.describe(tool_name, args)
        place = session.driver.place(tool_name, args)
        approval = self.store.queue_approval(session.record.name, tool_name, args, context, place)
        log.info("%s: %s #%d waits for approval", session.record.name, tool_name, approval.id)
        return approval

    async def approve(self, approval_id: int, by: str) -> Approval:
        """Run an approved call. Raises ValueError if it isn't pending any more."""
        approval = self.store.get_approval(approval_id)
        if approval is None or not self.store.decide(approval_id, "approved", by):
            raise ValueError("This request was already decided.")
        session = self.sessions.get(approval.session)
        try:
            if session is None:
                raise ToolError("The session no longer exists.")
            # The browser may have moved on (or restarted) since the request came in.
            session.driver.remember(approval.tool, approval.args, approval.place)
            result = await session.run_tool(approval.tool, approval.args)
            if not isinstance(result, str):
                raise ToolError("A tool that waits for approval cannot give a file.")
        except Exception as e:  # noqa: BLE001 - recorded on the approval for both sides
            message = str(e) if isinstance(e, ToolError) else "Sending failed unexpectedly."
            log.warning(
                "%s: approved %s #%d failed: %s", approval.session, approval.tool, approval_id, e
            )
            self.store.decide(approval_id, "failed", "", message, expect="approved")
        else:
            self.store.decide(approval_id, "sent", "", result, expect="approved")
        updated = self.store.get_approval(approval_id)
        assert updated is not None
        return updated

    def reject(self, approval_id: int, by: str, note: str = "") -> None:
        if not self.store.decide(approval_id, "rejected", by, note):
            raise ValueError("This request was already decided.")

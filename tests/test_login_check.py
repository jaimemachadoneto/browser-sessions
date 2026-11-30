"""The sign-in check: the automatic sign-in, the count of its tries and the lock, and the
username it types when the service has no password. Also the sign-in that a tool call
starts when the site signed out."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from browser_sessions.drivers.base import LoginRequired, LoginState, ToolError
from browser_sessions.sessions import (
    MAX_SIGN_IN_TRIES,
    BrowserSession,
    Health,
    LoginCheck,
    Status,
    login_check,
    sign_in_status,
)
from browser_sessions.store import SessionRecord
from tests.conftest import FakeDriver, make_settings

pytestmark = pytest.mark.anyio

PASSWORD = "correct-password"


class SignInDriver(FakeDriver):
    can_sign_in = True

    def __init__(
        self,
        state: LoginState,
        fails: bool = False,
        works: bool = True,
        submits: bool = True,
    ) -> None:
        self.state, self.fails, self.works, self.submits = state, fails, works, submits
        self.typed: list[str] = []
        self.signed: list[tuple[str, str]] = []
        self.state_errors = 0  # login_state raises after this many calls (0: never)
        self.state_calls = 0

    async def login_state(self, page: Any) -> LoginState:
        self.state_calls += 1
        if self.state_errors and self.state_calls > self.state_errors:
            raise TimeoutError
        return self.state

    async def prefill_login(self, page: Any, username: str) -> None:
        self.typed.append(username)
        if self.fails:
            raise RuntimeError("the form changed")

    async def sign_in(self, page: Any, username: str, password: str, count_try: Any) -> None:
        if not self.submits:
            raise ToolError("No Educamos page is open")
        count_try()
        self.signed.append((username, password))
        if self.fails:
            # As a Playwright error: its call log has the value that was typed.
            raise RuntimeError(f'Timeout 30000ms exceeded. Call log: - fill("{password}")')
        if self.works:
            self.state = LoginState.LOGGED_IN


class Counter:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self) -> None:
        self.n += 1


async def check(driver: SignInDriver, counter: Counter, **kw: Any) -> LoginCheck:
    return await login_check(driver, None, "escola", "pau", PASSWORD, count_try=counter, **kw)


async def test_the_service_signs_in_when_it_has_the_password() -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED), Counter()
    assert await check(driver, counter) == LoginCheck(LoginState.LOGGED_IN, signed_in=True)
    assert driver.signed == [("pau", PASSWORD)] and counter.n == 1


async def test_a_sign_in_that_does_not_work_is_a_failure() -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED, works=False), Counter()
    assert await check(driver, counter) == LoginCheck(LoginState.LOGIN_REQUIRED, signed_in=False)
    assert counter.n == 1


async def test_a_try_counts_before_the_password_goes_even_if_the_check_then_fails() -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED, works=False), Counter()
    driver.state_errors = 1  # the state check after the try raises
    with pytest.raises(TimeoutError):
        await check(driver, counter)
    assert counter.n == 1


async def test_a_step_that_does_not_send_the_password_does_not_count() -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED, submits=False), Counter()
    assert (await check(driver, counter)).signed_in is None
    assert counter.n == 0


async def test_the_log_of_a_failed_sign_in_has_no_password(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED, fails=True), Counter()
    assert (await check(driver, counter)).signed_in is False
    assert any("escola" in r.getMessage() for r in caplog.records)
    assert all(PASSWORD not in r.getMessage() for r in caplog.records)


async def test_a_locked_session_does_not_try_and_only_types_the_username() -> None:
    driver, counter = SignInDriver(LoginState.LOGIN_REQUIRED), Counter()
    assert await check(driver, counter, locked=True) == LoginCheck(LoginState.LOGIN_REQUIRED)
    assert driver.signed == [] and driver.typed == ["pau"] and counter.n == 0


async def test_a_driver_that_cannot_sign_in_only_types_the_username() -> None:
    class NoSignInDriver(SignInDriver):
        can_sign_in = False

    driver, counter = NoSignInDriver(LoginState.LOGIN_REQUIRED), Counter()
    assert (await check(driver, counter)).signed_in is None
    assert driver.signed == [] and driver.typed == ["pau"]


async def test_the_username_is_typed_when_there_is_no_password() -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED)
    assert await login_check(driver, None, "escola", "pau") == LoginCheck(LoginState.LOGIN_REQUIRED)
    assert driver.typed == ["pau"] and driver.signed == []


@pytest.mark.parametrize("state", [LoginState.LOGGED_IN, LoginState.UNKNOWN])
async def test_nothing_is_typed_when_no_sign_in_is_needed(state: LoginState) -> None:
    driver, counter = SignInDriver(state), Counter()
    assert await check(driver, counter) == LoginCheck(state)
    assert driver.typed == [] and driver.signed == []


async def test_nothing_is_typed_when_no_username_is_set() -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED)
    await login_check(driver, None, "escola", "", PASSWORD, count_try=Counter())
    assert driver.typed == [] and driver.signed == []


async def test_a_failed_fill_is_logged_and_does_not_hide_the_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED, fails=True)
    assert (await login_check(driver, None, "escola", "pau")).state is LoginState.LOGIN_REQUIRED
    (record,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "escola" in record.getMessage() and "the form changed" in record.getMessage()


# --- the status and the lock --------------------------------------------------------


def test_the_status_is_locked_at_the_maximum_count() -> None:
    failed = LoginCheck(LoginState.LOGIN_REQUIRED, signed_in=False)
    assert sign_in_status(failed, 1) == (Status.LOGIN_REQUIRED, 1)
    assert sign_in_status(failed, MAX_SIGN_IN_TRIES) == (Status.SIGN_IN_LOCKED, 2)
    assert sign_in_status(LoginCheck(LoginState.LOGIN_REQUIRED), 2) == (Status.SIGN_IN_LOCKED, 2)


def test_an_unknown_state_is_unresponsive_also_at_the_maximum_count() -> None:
    check = LoginCheck(LoginState.UNKNOWN, signed_in=False)
    assert sign_in_status(check, MAX_SIGN_IN_TRIES) == (Status.UNRESPONSIVE, MAX_SIGN_IN_TRIES)


@pytest.mark.parametrize(
    "result",
    [LoginCheck(LoginState.LOGGED_IN, signed_in=True), LoginCheck(LoginState.LOGGED_IN)],
)
def test_a_signed_in_session_clears_the_count(result: LoginCheck) -> None:
    # Also a sign-in that a person did in the live view: that is the human fix.
    assert sign_in_status(result, MAX_SIGN_IN_TRIES) == (Status.LOGGED_IN, 0)


# --- the browser session: the count in the database, and the retry of a tool call ----


class Recorder:
    """The manager's side: the count of failed tries, as the database keeps it."""

    def __init__(self, session: BrowserSession, failures: int = 0) -> None:
        self.session, self.saved = session, []
        self.set(failures)

    def set(self, failures: int) -> None:
        self.session.record = SessionRecord(**{**vars(self.session.record),
                                               "sign_in_failures": failures})  # fmt: skip

    def count_try(self, name: str) -> None:
        self.saved.append("+1")
        self.set(self.session.record.sign_in_failures + 1)

    def reset(self, name: str) -> None:
        self.saved.append("0")
        self.set(0)


def browser_session(tmp_path: Path, driver: SignInDriver, failures: int = 0) -> Any:
    """A BrowserSession without a browser: the driver works on no page."""
    record = SessionRecord("escola", "fake", "https://a", 1.0, frozenset(), username="pau")
    session: Any = BrowserSession.__new__(BrowserSession)
    session.record, session.driver = record, driver
    session.settings = make_settings(tmp_path)
    session.health = Health()
    session._lock = asyncio.Lock()
    session._box = None
    recorder = Recorder(session, failures)
    session._count_try, session._reset_failures = recorder.count_try, recorder.reset

    async def no_browser() -> None:
        return None

    session._ensure_running = no_browser
    session.recorder = recorder
    return session


@pytest.fixture
def password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("browser_sessions.sessions.session_password", lambda r, b: PASSWORD)


@pytest.mark.usefixtures("password")
async def test_a_check_counts_a_failed_try_and_locks_at_the_maximum(tmp_path: Path) -> None:
    session = browser_session(tmp_path, SignInDriver(LoginState.LOGIN_REQUIRED, works=False))
    assert (await session.check()).status is Status.LOGIN_REQUIRED
    assert (await session.check()).status is Status.SIGN_IN_LOCKED
    assert session.recorder.saved == ["+1", "+1"]
    assert (await session.check()).status is Status.SIGN_IN_LOCKED  # no third try
    assert session.recorder.saved == ["+1", "+1"] and len(session.driver.signed) == 2


@pytest.mark.usefixtures("password")
async def test_a_check_that_signs_in_clears_the_count(tmp_path: Path) -> None:
    session = browser_session(tmp_path, SignInDriver(LoginState.LOGIN_REQUIRED), failures=1)
    session.health.last_used_at = 123.0
    assert (await session.check()).status is Status.LOGGED_IN
    assert session.recorder.saved == ["+1", "0"]
    assert session.health.last_used_at == 123.0


@pytest.mark.usefixtures("password")
async def test_a_check_saves_nothing_when_the_count_does_not_change(tmp_path: Path) -> None:
    session = browser_session(tmp_path, SignInDriver(LoginState.LOGGED_IN))
    assert (await session.check()).status is Status.LOGGED_IN
    assert session.recorder.saved == []


class CallDriver(SignInDriver):
    """A tool that finds the site signed out on its first calls."""

    def __init__(self, state: LoginState, signed_out_calls: int, **kw: Any) -> None:
        super().__init__(state, **kw)
        self.signed_out_calls, self.calls = signed_out_calls, 0

    async def call(self, page: Any, tool_name: str, args: dict[str, Any]) -> str:
        self.calls += 1
        if self.calls <= self.signed_out_calls:
            self.state = LoginState.LOGIN_REQUIRED
            raise LoginRequired
        return "the result"


@pytest.mark.usefixtures("password")
async def test_a_tool_call_signs_in_and_runs_again_one_time(tmp_path: Path) -> None:
    driver = CallDriver(LoginState.LOGGED_IN, signed_out_calls=1)
    session = browser_session(tmp_path, driver)
    assert await session.run_tool("echo", {"text": "x"}) == "the result"
    assert driver.calls == 2 and len(driver.signed) == 1


@pytest.mark.usefixtures("password")
async def test_a_tool_call_does_not_run_again_when_the_sign_in_fails(tmp_path: Path) -> None:
    driver = CallDriver(LoginState.LOGGED_IN, signed_out_calls=1, works=False)
    session = browser_session(tmp_path, driver)
    with pytest.raises(LoginRequired):
        await session.run_tool("echo", {"text": "x"})
    assert driver.calls == 1


@pytest.mark.usefixtures("password")
async def test_a_tool_call_signs_in_only_one_time(tmp_path: Path) -> None:
    driver = CallDriver(LoginState.LOGGED_IN, signed_out_calls=5)
    session = browser_session(tmp_path, driver)
    with pytest.raises(LoginRequired):
        await session.run_tool("echo", {"text": "x"})
    assert driver.calls == 2 and len(driver.signed) == 1

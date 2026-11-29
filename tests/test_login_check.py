"""The health check's sign-in check, and the username it types when the form shows."""

from __future__ import annotations

from typing import Any

import pytest

from browser_sessions.drivers.base import LoginState
from browser_sessions.sessions import login_check
from tests.conftest import FakeDriver

pytestmark = pytest.mark.anyio


class SignInDriver(FakeDriver):
    def __init__(self, state: LoginState, fails: bool = False) -> None:
        self.state, self.fails, self.typed = state, fails, []

    async def login_state(self, page: Any) -> LoginState:
        return self.state

    async def prefill_login(self, page: Any, username: str) -> None:
        self.typed.append(username)
        if self.fails:
            raise RuntimeError("the form changed")


async def test_the_username_is_typed_when_a_sign_in_is_needed() -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED)
    assert await login_check(driver, None, "escola", "pau") is LoginState.LOGIN_REQUIRED
    assert driver.typed == ["pau"]


@pytest.mark.parametrize("state", [LoginState.LOGGED_IN, LoginState.UNKNOWN])
async def test_no_username_is_typed_when_no_sign_in_is_needed(state: LoginState) -> None:
    driver = SignInDriver(state)
    assert await login_check(driver, None, "escola", "pau") is state
    assert driver.typed == []


async def test_no_username_is_typed_when_none_is_set() -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED)
    await login_check(driver, None, "escola", "")
    assert driver.typed == []


async def test_a_failed_fill_is_logged_and_does_not_hide_the_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = SignInDriver(LoginState.LOGIN_REQUIRED, fails=True)
    assert await login_check(driver, None, "escola", "pau") is LoginState.LOGIN_REQUIRED
    (record,) = [r for r in caplog.records if r.levelname == "WARNING"]
    assert "escola" in record.getMessage() and "the form changed" in record.getMessage()

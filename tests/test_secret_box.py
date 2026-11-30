"""Envelope encryption of the secrets that the owner types, such as a site password."""

from __future__ import annotations

import base64
import os

import pytest

from browser_sessions.secret_box import SecretBox, SecretError

KEY = os.urandom(32)
CONTEXT = "colegio@1764500000.0"


def test_a_secret_comes_back_with_the_same_key_and_context() -> None:
    sealed = SecretBox(KEY).seal("correct-password", CONTEXT)
    assert SecretBox(KEY).open(sealed, CONTEXT) == "correct-password"


def test_the_sealed_text_does_not_contain_the_secret() -> None:
    sealed = SecretBox(KEY).seal("correct-password", CONTEXT)
    assert "correct-password" not in sealed
    assert b"correct-password" not in base64.b64decode(sealed + "==", altchars=b"-_")


def test_each_seal_is_different() -> None:
    box = SecretBox(KEY)
    assert box.seal("x", CONTEXT) != box.seal("x", CONTEXT)  # a new data key each time


def test_another_master_key_cannot_open_it() -> None:
    sealed = SecretBox(KEY).seal("correct-password", CONTEXT)
    with pytest.raises(SecretError):
        SecretBox(os.urandom(32)).open(sealed, CONTEXT)


def test_a_secret_of_one_session_does_not_open_for_another() -> None:
    sealed = SecretBox(KEY).seal("correct-password", CONTEXT)
    with pytest.raises(SecretError):
        SecretBox(KEY).open(sealed, "other@1764500000.0")


@pytest.mark.parametrize("bad", ["", "not sealed", "eyJ2IjogMX0"])
def test_a_damaged_value_is_an_error(bad: str) -> None:
    with pytest.raises(SecretError):
        SecretBox(KEY).open(bad, CONTEXT)


def test_a_changed_byte_is_an_error() -> None:
    sealed = SecretBox(KEY).seal("correct-password", CONTEXT)
    changed = sealed[:-6] + ("A" if sealed[-6] != "A" else "B") + sealed[-5:]
    with pytest.raises(SecretError):
        SecretBox(KEY).open(changed, CONTEXT)


def test_the_master_key_must_be_32_bytes() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        SecretBox(os.urandom(16))


def test_a_value_of_another_master_key_id_is_refused() -> None:
    sealed = SecretBox(KEY, "1").seal("correct-password", CONTEXT)
    with pytest.raises(SecretError):
        SecretBox(KEY, "2").open(sealed, CONTEXT)

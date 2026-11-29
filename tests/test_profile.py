"""The browser profile keeps a site's sign-in across a restart."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from browser_sessions.sessions import restore_last_session


def test_a_new_profile_restores_its_last_session(tmp_path: Path) -> None:
    restore_last_session(tmp_path)
    prefs = json.loads((tmp_path / "Default" / "Preferences").read_text())
    assert prefs["session"]["restore_on_startup"] == 1


def test_the_other_preferences_stay(tmp_path: Path) -> None:
    prefs_file = tmp_path / "Default" / "Preferences"
    prefs_file.parent.mkdir()
    prefs_file.write_text(json.dumps({
        "intl": {"accept_languages": "es-ES"},
        "session": {"restore_on_startup": 5, "startup_urls": []},
    }))  # fmt: skip
    restore_last_session(tmp_path)
    prefs = json.loads(prefs_file.read_text())
    assert prefs["intl"] == {"accept_languages": "es-ES"}
    assert prefs["session"] == {"restore_on_startup": 1, "startup_urls": []}


def test_a_broken_preferences_file_is_replaced(tmp_path: Path) -> None:
    # Chromium rewrites the file while it runs; a crash can leave half of it.
    prefs_file = tmp_path / "Default" / "Preferences"
    prefs_file.parent.mkdir()
    prefs_file.write_text('{"session": {"restore_on')
    restore_last_session(tmp_path)
    assert json.loads(prefs_file.read_text())["session"]["restore_on_startup"] == 1


def test_a_broken_preferences_file_is_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    prefs_file = tmp_path / "Default" / "Preferences"
    prefs_file.parent.mkdir()
    prefs_file.write_text("{broken")
    restore_last_session(tmp_path)
    assert "Preferences" in caplog.text
    assert not list(prefs_file.parent.glob("*.tmp"))  # the write leaves no temporary file

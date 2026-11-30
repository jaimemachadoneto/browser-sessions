"""What the session's programs (Xvfb, x11vnc, Chromium) get as their environment."""

from __future__ import annotations

import pytest

from browser_sessions.display import display_env


def test_points_at_the_virtual_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    env = display_env(":101")
    assert env["DISPLAY"] == ":101"
    assert "WAYLAND_DISPLAY" not in env


def test_leaves_out_the_hosts_library_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # A host library path can hold libraries built for another glibc than the
    # browser's: Chromium then fails to start.
    monkeypatch.setenv("LD_LIBRARY_PATH", "/nix/store/x-alsa-lib/lib")
    monkeypatch.setenv("HOME", "/home/someone")
    env = display_env(":101")
    assert "LD_LIBRARY_PATH" not in env
    assert env["HOME"] == "/home/someone"


def test_the_browser_does_not_get_the_secrets_of_the_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "BWS_MASTER_KEY",
        "BWS_SECRET_KEY",
        "BWS_OIDC_CLIENT_SECRET",
        "BWS_ADMIN_PASSWORD",
    ):
        monkeypatch.setenv(name, "secret")
    monkeypatch.setenv("TZ", "Europe/Madrid")
    env = display_env(":101")
    assert not [k for k in env if k.startswith("BWS_")]
    assert env["TZ"] == "Europe/Madrid"

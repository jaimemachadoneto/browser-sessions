"""Each module loads on its own, whatever loaded first: a circular import must not hide."""

from __future__ import annotations

import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "module", ["browser_sessions.downloads", "browser_sessions.mcp_router", "browser_sessions.app"]
)
def test_a_module_loads_in_a_new_interpreter(module: str) -> None:
    run = subprocess.run(  # noqa: S603 - the module names are the constants above
        [sys.executable, "-c", f"import {module}"], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stderr

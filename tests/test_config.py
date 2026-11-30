"""The master key of the service comes from the environment, never from a file or the
database."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from tests.conftest import make_settings


def test_the_master_key_comes_from_its_variable(tmp_path: Path) -> None:
    key = os.urandom(32)
    settings = make_settings(tmp_path, BWS_MASTER_KEY=base64.b64encode(key).decode())
    assert settings.master_key == key
    assert base64.b64encode(key).decode() not in repr(settings)
    assert str(list(key)) not in repr(settings)


def test_no_master_key_means_no_saved_passwords(tmp_path: Path) -> None:
    assert make_settings(tmp_path).master_key is None


@pytest.mark.parametrize("bad", ["not base64!", base64.b64encode(b"short").decode()])
def test_a_bad_master_key_stops_the_start(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError, match="BWS_MASTER_KEY"):
        make_settings(tmp_path, BWS_MASTER_KEY=bad)

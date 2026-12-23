"""Put src/ on sys.path so tests import modules by bare name, like src/todo.py does."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC_DIR))

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_herdr(monkeypatch, tmp_path_factory):
    """Tests never reach the user's herdr, terminal or cache: herdr resolves
    to a missing binary (tests that need herdr fake `launcher._herdr` or set
    HERDR_BIN_PATH themselves), opening a terminal is refused, and the cache
    (context files, start locks) lives in a temp folder."""
    import launcher

    monkeypatch.setenv("HERDR_BIN_PATH", "/nonexistent/herdr-blocked-in-tests")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path_factory.mktemp("cache")))

    def no_terminal(*args, **kwargs):
        raise RuntimeError("tests must not open a terminal")

    monkeypatch.setattr(launcher, "_spawn_terminal", no_terminal)

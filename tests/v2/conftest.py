"""Shared test setup for v2: no test ever creates a real uv virtualenv (that would need the network)."""
import pytest

from v2 import commands


@pytest.fixture(autouse=True)
def _no_uv(monkeypatch):
    """Command detection behaves as if `uv` were not installed; tests of the uv path patch it back."""
    monkeypatch.setattr(commands, "find_uv", lambda: None)

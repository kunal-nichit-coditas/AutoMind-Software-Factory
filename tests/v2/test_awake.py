"""keep_awake: hold off Windows sleep during a run (ctypes is mocked; the real call is never made)."""
import threading
from types import SimpleNamespace

import pytest

from v2 import awake

HOLD, RELEASE = 0x80000001, 0x80000000


@pytest.fixture
def windows(monkeypatch):
    """Pretend to be on Windows; returns the list of (flags, thread) the API was called with."""
    calls = []

    def set_state(flags):
        calls.append((flags, threading.get_ident()))
        return RELEASE
    kernel32 = SimpleNamespace(SetThreadExecutionState=set_state)
    monkeypatch.setattr(awake, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(awake, "ctypes", SimpleNamespace(windll=SimpleNamespace(kernel32=kernel32), c_uint=int))
    return calls


def test_holds_during_the_block_and_releases_on_the_same_thread(windows):
    said = []
    with awake.keep_awake(said.append):
        assert [flags for flags, _ in windows] == [HOLD]
    assert [flags for flags, _ in windows] == [HOLD, RELEASE]
    assert len({thread for _, thread in windows}) == 1
    assert "awake" in said[0]


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_releases_when_the_run_crashes(windows, error):
    with pytest.raises(error):
        with awake.keep_awake():
            raise error
    assert [flags for flags, _ in windows] == [HOLD, RELEASE]


def test_a_failing_or_refusing_api_never_stops_the_run(windows, monkeypatch):
    said = []
    monkeypatch.setattr(awake, "ctypes", SimpleNamespace())  # no windll at all
    with awake.keep_awake(said.append):
        pass
    refuse = SimpleNamespace(kernel32=SimpleNamespace(SetThreadExecutionState=lambda flags: 0))
    monkeypatch.setattr(awake, "ctypes", SimpleNamespace(windll=refuse, c_uint=int))
    with awake.keep_awake(said.append):
        pass
    assert len(said) == 2 and all("Could not" in text for text in said)


def test_no_op_on_other_systems(windows, monkeypatch):
    monkeypatch.setattr(awake, "sys", SimpleNamespace(platform="linux"))
    said = []
    with awake.keep_awake(said.append):
        pass
    assert windows == [] and said == []

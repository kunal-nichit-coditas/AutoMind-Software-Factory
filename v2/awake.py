"""Keep Windows from going to sleep while a run is active (a sleeping PC stalls every subprocess until it times out)."""
import contextlib
import ctypes
import sys
from typing import Callable, Iterator

ES_CONTINUOUS = 0x80000000  # the state holds until this thread changes it again
ES_SYSTEM_REQUIRED = 0x00000001  # no automatic sleep; the display may still turn off


@contextlib.contextmanager
def keep_awake(log: Callable[[str], None] | None = None) -> Iterator[None]:
    """Hold off automatic sleep for the duration of the block; a no-op outside Windows.

    Windows ties the state to the calling thread, and a `with` block stays on one thread, so the thread that
    executes the run holds it. No power setting changes, and Windows drops the state if the process dies.
    A failure is only reported (to `log`): the run goes on without it.
    """
    held = sys.platform == "win32" and _set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    if log is not None and sys.platform == "win32":
        log("Keeping this PC awake while the run is active (the display may turn off)." if held else
            "Could not keep this PC awake: turn off automatic sleep yourself for long runs.")
    try:
        yield
    finally:
        if held:
            _set_state(ES_CONTINUOUS)


def _set_state(flags: int) -> bool:
    try:
        return ctypes.windll.kernel32.SetThreadExecutionState(ctypes.c_uint(flags)) != 0  # 0: Windows refused
    except Exception:
        return False

"""Replay: play a saved run's events back without calling the model.

Reads `events.jsonl` from a finished run folder and re-emits every event into a
fresh log, pausing between events like the original run did (scaled by `speed`).
The source folder is only read, never written.
"""
import time
from pathlib import Path
from typing import Callable

from events import EventLog


def replay_gaps(events: list[dict], speed: float, cap: float = 3.0) -> list[float]:
    """Seconds to wait before each event: 0 for the first, then the scaled, capped time gap."""
    gaps = [0]
    for before, after in zip(events, events[1:]):
        gaps.append(min((after["t"] - before["t"]) / speed, cap))
    return gaps[:len(events)]


def replay(run_dir: Path, log: EventLog, speed: float = 1.0,
           sleep: Callable[[float], None] = time.sleep) -> str:
    """Re-emit a recorded run into `log`; returns the recorded final status."""
    path = Path(run_dir) / "events.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"no events.jsonl in {run_dir} - is it a run folder?")
    recorded = EventLog.load(path)
    status = ""
    for event, gap in zip(recorded, replay_gaps(recorded, speed)):
        if gap > 0:
            sleep(gap)
        data = {k: v for k, v in event.items() if k not in ("i", "t", "type")}
        if event["type"] == "run_started":
            data["replay"] = True
        elif event["type"] == "run_finished":
            status = data.get("status", "")
        log.emit(event["type"], **data)
    return status

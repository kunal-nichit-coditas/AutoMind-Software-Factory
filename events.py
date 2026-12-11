"""Event log: every factory step is recorded here, once.

The terminal printer, the browser dashboard (which polls `since(n)` from
another thread) and replay mode all read this one stream.
"""
import json
import sys
import threading
import time
from pathlib import Path


class EventLog:
    """Thread-safe, append-only list of events, optionally mirrored to a JSONL file."""

    def __init__(self, path: Path | None, echo: bool = True):
        self.path = path
        self.echo = echo
        self._events: list[dict] = []
        self._lock = threading.Lock()

    def emit(self, type: str, **data) -> dict:
        """Record an event. `i` and `t` are assigned here, never by callers."""
        with self._lock:
            event = {**data, "i": len(self._events), "t": time.time(), "type": type}
            self._events.append(event)
            if self.path is not None:
                with open(self.path, "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
        if self.echo:
            print_event(event)
        return event

    def since(self, n: int) -> list[dict]:
        """Events with index >= n (what a poller has not seen yet)."""
        with self._lock:
            return list(self._events[n:])

    @staticmethod
    def load(path: Path) -> list[dict]:
        """Read events back from a JSONL file."""
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]


def format_event(event: dict) -> str:
    """One friendly line per event; station names in uppercase."""
    kind = event.get("type", "")
    station = str(event.get("station", "")).upper()

    if kind == "run_started":
        badge = " (replay)" if event.get("replay") else ""
        return f"■ RUN STARTED{badge}: {event.get('request', '')}"
    if kind == "station_started":
        return f"▶ {station} (attempt {event.get('attempt', 1)})"
    if kind == "llm_call":
        return f"  ✎ {station} asked the model → {event.get('file', '')}"
    if kind == "files_written":
        line = f"  ✎ {station} wrote {len(event.get('written', []))} file(s)"
        refused = event.get("refused", [])
        if refused:
            line += f", refused {len(refused)} unsafe path(s)"
        return line
    if kind == "tests_result":
        return "  ⚖ " + tests_summary(event.get("ok", False), event.get("passed", 0), event.get("failed", 0),
                                     event.get("timed_out", False))
    if kind == "decision":
        return f"  ⚖ {event.get('text', '')}"
    if kind == "checkpoint_waiting":
        if event.get("kind") == "approve_spec":
            return "  ✋ waiting for you: approve the spec? (approve / edit / stop)"
        return f"  ✋ waiting for you: {event.get('question', '')}"
    if kind == "checkpoint_answered":
        decision = event.get("decision", "")
        feedback = event.get("feedback", "")
        return f"  ✔ you said: {decision}" + (f" — {feedback}" if feedback else "")
    if kind == "station_finished":
        mark = "✔" if event.get("status") == "passed" else "✘"
        return f"{mark} {station} {event.get('status', '')}"
    if kind == "run_finished":
        return f"■ RUN FINISHED: {event.get('status', '')}"
    if kind == "stage":
        return f"■ STAGE {event.get('name', '')}"
    if kind == "task_started":
        return f"▶ TASK {event.get('id', '')} {event.get('title', '')} (attempt {event.get('attempt', 1)})"
    if kind == "task_finished":
        mark = "✔" if event.get("status") in ("done", "passed", "merged") else "✘"
        return f"{mark} TASK {event.get('id', '')} {event.get('status', '')}"
    if kind == "gate_result":
        if event.get("ok"):
            return "  ✓ gates passed"
        return f"  ✗ gates failed: {event.get('notes', '')}"
    if kind == "pr":
        if event.get("mode") == "local":
            return "  ⇄ local merge"
        return f"  ⇄ {'merged ' if event.get('merged') else ''}PR {event.get('url', '')}"
    if kind == "llm_usage":
        tokens_in, tokens_out = event.get("prompt_tokens"), event.get("completion_tokens")
        tokens = "? tokens" if tokens_in is None else f"{tokens_in}→{tokens_out} tokens"
        return f"  · {event.get('role', '')} {tokens} {event.get('seconds', 0):.1f}s"
    if kind == "provider_switched":
        return (f"  ⇆ {event.get('role', '')}: provider {event.get('from', '')} → {event.get('to', '')}"
                f" ({event.get('reason', '')})")
    if kind == "report_sent":
        if event.get("ok"):
            return "  ↑ report sent"
        return f"  ↑ report failed: {event.get('error', '')}"
    if kind == "change_request_received":
        return f"  ✎ change request {event.get('id', '')}: {event.get('text', '')}"
    if kind == "change_request_applied":
        return f"  ✔ change request {event.get('id', '')} applied: {event.get('summary', '')}"
    if kind == "human_input":
        return f"  ✋ human: {event.get('question', '')} → {event.get('answer', '')}"
    return f"· {kind}"


def tests_summary(ok: bool, passed: int, failed: int, timed_out: bool = False) -> str:
    """Short words for a test run: 'tests passed 3/3', 'tests failed 1/3', 'tests timed out', 'no tests ran'."""
    if timed_out:
        return "tests timed out"
    if passed + failed == 0:
        return "no tests ran"
    if ok:
        return f"tests passed {passed}/{passed + failed}"
    return f"tests failed {failed}/{passed + failed}"


def print_event(event: dict) -> None:
    """Print one event line; never crash on a console that cannot show a symbol."""
    line = format_event(event)
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(encoding, errors="replace").decode(encoding), flush=True)

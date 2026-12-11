"""The progress reporter: POSTs the run's metrics to the central URL on a timer and after key events.

It never raises into the run. Every attempt logs a `report_sent` event and appends the payload
(without the auth header) to `.factory/reports.jsonl`, which is also evidence for the judges.
"""
import json
import threading
import time
import urllib.error
import urllib.request

from v2.metrics import metrics
from v2.runctx2 import RunV2
from v2.settings import Settings
from v2.tasks import load_tasks

TIMEOUT_S = 10
DEBOUNCE_S = 10  # notify() sends at most this often


def report_payload(m: dict) -> dict:
    """THE place to adapt to the buildathon's reporting protocol: metrics in, request body out."""
    return m


def parse_auth_header(text: str) -> tuple[str, str] | None:
    """`"Header-Name: value"` -> (name, value); None when blank or malformed."""
    name, sep, value = text.partition(":")
    if not sep or not name.strip():
        return None
    return name.strip(), value.strip()


class Reporter:
    def __init__(self, settings: Settings, run: RunV2 | None = None, clock=time.monotonic):
        self.run = run  # run_v2 calls attach(run) once the run exists
        self.settings = settings
        self.cfg = settings.report
        self.clock = clock
        self._wake = threading.Event()   # set by notify() and stop()
        self._stopping = False
        self._thread: threading.Thread | None = None
        self._send_lock = threading.Lock()
        self._last_sent = float("-inf")
        self._warned = False

    def attach(self, run: RunV2) -> None:
        self.run = run

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.url)

    def start(self) -> None:
        """Send once now, then keep reporting every `interval_s` from a daemon thread."""
        if not self.enabled:
            self.run.log.emit("decision", text="no [report] url configured -> progress is not reported")
            return
        self.send()
        self._thread = threading.Thread(target=self._loop, name="reporter", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        """A key event happened: report soon (the thread debounces to one send per DEBOUNCE_S)."""
        self._wake.set()

    def stop(self) -> None:
        """Send the final report synchronously and end the thread."""
        if not self.enabled:
            return
        self._stopping = True
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT_S + 2)
        self.send()

    def _loop(self) -> None:
        while not self._stopping:
            woken = self._wake.wait(self.cfg.interval_s)
            if self._stopping:
                return
            self._wake.clear()
            if woken:
                wait = DEBOUNCE_S - (self.clock() - self._last_sent)
                if wait > 0 and self._sleep_unless_stopping(wait):
                    return
            self.send()

    def _sleep_unless_stopping(self, seconds: float) -> bool:
        """Sleep up to `seconds`, ending early when stop() is called; True if stopping."""
        deadline = self.clock() + seconds
        while not self._stopping and self.clock() < deadline:
            time.sleep(min(0.05, max(0.0, deadline - self.clock())))
        return self._stopping

    def send(self) -> bool:
        """Build and POST one report; logs `report_sent`, never raises."""
        with self._send_lock:
            self._last_sent = self.clock()
            ok, status_code, error, payload = False, None, "", None
            try:
                payload = report_payload(metrics(self.run.log.since(0), self.settings, time.time(), self._tasks()))
                status_code = self._post(payload)
                ok = 200 <= status_code < 300
                error = "" if ok else f"HTTP {status_code}"
            except urllib.error.HTTPError as e:
                status_code, error = e.code, f"HTTP {e.code}"
            except Exception as e:  # a dead server must never stop the factory
                error = f"{type(e).__name__}: {e}"
            self._remember(payload)
            self.run.log.emit("report_sent", ok=ok, status_code=status_code, error=error)
            return ok

    def _tasks(self):
        try:
            return load_tasks(self.run)
        except Exception:  # no plan yet
            return None

    def _post(self, payload: dict) -> int:
        request = urllib.request.Request(self.cfg.url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json"})
        auth = parse_auth_header(self.cfg.auth_header)
        if auth:
            request.add_header(*auth)  # never logged or saved
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return response.status

    def _remember(self, payload: dict | None) -> None:
        if payload is None:
            return
        try:
            with open(self.run.factory_dir / "reports.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

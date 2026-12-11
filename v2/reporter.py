"""The progress reporter: POSTs the run's metrics to the central URL on a timer and after key events.

It never raises into the run. Every attempt logs a `report_sent` event and appends the payload
(without the auth header) to `.factory/reports.jsonl`, which is also evidence for the judges.
"""
import json
import re
import threading
import time
import urllib.error
import urllib.parse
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a failure: the auth header must never be forwarded to another place."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def redact_url(url: str) -> str:
    """The URL without user:password@ and without the query string or fragment."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.rpartition("@")[2]
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


def redact(text: str, url: str = "") -> str:
    """Error text that is safe to log: the configured URL and any other URL lose userinfo and query."""
    if url:
        text = text.replace(url, redact_url(url))
    return re.sub(r"https?://\S+", lambda m: redact_url(m.group(0)), text)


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
        self._send_now = False

    def attach(self, run: RunV2) -> None:
        self.run = run

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.url)

    def start(self) -> None:
        """Ask the reporter thread to send now (returns at once), then every `interval_s`."""
        if not self.enabled:
            self.run.log.emit("decision", text="no [report] url configured -> progress is not reported")
            return
        self._send_now = True
        self._thread = threading.Thread(target=self._loop, name="reporter", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        """A key event happened: report soon (the thread debounces to one send per DEBOUNCE_S)."""
        self._wake.set()

    def stop(self) -> None:
        """End the thread and send exactly one final report; all of it within about TIMEOUT_S + 2 seconds."""
        if not self.enabled:
            return
        deadline = time.monotonic() + TIMEOUT_S + 2
        self._stopping = True
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=TIMEOUT_S + 1)  # a send in flight is itself capped at TIMEOUT_S
        remaining = max(deadline - time.monotonic(), 1.0)
        if self._send_lock.acquire(timeout=remaining):
            try:
                self._send(max(deadline - time.monotonic(), 1.0))
            finally:
                self._send_lock.release()

    def _loop(self) -> None:
        while not self._stopping:
            woken = self._wake.wait(0 if self._send_now else self.cfg.interval_s)
            if self._stopping:
                return
            self._wake.clear()
            if woken and not self._send_now:
                wait = DEBOUNCE_S - (self.clock() - self._last_sent)
                if wait > 0 and self._sleep_unless_stopping(wait):
                    return
            self._send_now = False
            self.send()

    def _sleep_unless_stopping(self, seconds: float) -> bool:
        """Sleep up to `seconds`, ending early when stop() is called; True if stopping."""
        deadline = self.clock() + seconds
        while not self._stopping and self.clock() < deadline:
            time.sleep(min(0.05, max(0.0, deadline - self.clock())))
        return self._stopping

    def send(self) -> bool:
        """Build and POST one report (at most TIMEOUT_S); logs `report_sent`, never raises."""
        with self._send_lock:
            return self._send(TIMEOUT_S)

    def _send(self, timeout: float) -> bool:
        self._last_sent = self.clock()
        ok, status_code, error, payload = False, None, "", None
        try:
            payload = report_payload(metrics(self.run.log.since(0), self.settings, time.time(), self._tasks()))
            status_code, error = self._post_bounded(payload, timeout)
            ok = status_code is not None and 200 <= status_code < 300
            if ok:
                error = ""
        except Exception as e:  # never stop the factory
            error = redact(f"{type(e).__name__}: {e}", self.cfg.url)
        self._remember(payload)
        self.run.log.emit("report_sent", ok=ok, status_code=status_code, error=error)
        return ok

    def _post_bounded(self, payload: dict, timeout: float) -> tuple[int | None, str]:
        """POST in a daemon worker and wait at most `timeout` s; a hung worker is abandoned."""
        result: dict = {}

        def work():
            try:
                result["status"] = self._post(payload, timeout)
            except urllib.error.HTTPError as e:  # includes refused redirects
                result["status"], result["error"] = e.code, f"HTTP {e.code}"
            except TimeoutError:  # the socket timed out just before the join did: same outcome
                result["error"] = "timeout"
            except urllib.error.URLError as e:
                timed_out = isinstance(e.reason, TimeoutError)
                result["error"] = "timeout" if timed_out else redact(f"{type(e).__name__}: {e}", self.cfg.url)
            except Exception as e:
                result["error"] = redact(f"{type(e).__name__}: {e}", self.cfg.url)

        worker = threading.Thread(target=work, name="report-post", daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            return None, "timeout"
        status = result.get("status")
        if status is not None and not 200 <= status < 300 and "error" not in result:
            return status, f"HTTP {status}"
        return status, result.get("error", "")

    def _tasks(self):
        try:
            return load_tasks(self.run)
        except Exception:  # no plan yet
            return None

    def _post(self, payload: dict, timeout: float) -> int:
        request = urllib.request.Request(self.cfg.url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json"})
        auth = parse_auth_header(self.cfg.auth_header)
        if auth:
            request.add_header(*auth)  # never logged or saved
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status

    def _remember(self, payload: dict | None) -> None:
        if payload is None:
            return
        try:
            with open(self.run.factory_dir / "reports.jsonl", "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except OSError:
            pass

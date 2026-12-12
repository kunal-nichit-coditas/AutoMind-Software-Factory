"""The progress reporter: POSTs the run's metrics to the central URL on a timer and after key events.

It never raises into the run. Every attempt logs a `report_sent` event and appends the payload
(without the auth header) to `factory-logs/reports.jsonl`, which is also evidence for the judges.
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

TIMEOUT_S = 5  # Factory Floor guide: "use a short timeout (about 5 seconds)"
USER_AGENT = "AutoMind-Factory/2.0"  # the default Python-urllib agent is blocked by some proxies (HTTP 403, code 1010)
DEBOUNCE_S = 10  # notify() sends at most this often


# Factory Floor protocol (buildathon reporting guide): POST JSON to http://SERVER:8787/v1/events with
# "Authorization: Bearer <team token>". `pipeline` once at the start (our stage names, in order), a
# `heartbeat` every 60 s and on stage/status changes, and `done` at the end (compulsory).
STAGES = ["scout", "spec", "plan", "tasks", "accept", "deliver"]
FINISHED_OK = ("DONE", "PARTIAL")


def _status(m: dict, events: list[dict]) -> str:
    """The guide's four status words."""
    if m.get("status") in FINISHED_OK:
        return "done"
    if m.get("status") in ("FAILED", "BLOCKED", "CRASHED"):
        return "blocked"
    waiting = answered = 0
    for event in events:
        waiting += event.get("type") == "checkpoint_waiting"
        answered += event.get("type") == "checkpoint_answered"
    return "waiting_on_human" if waiting > answered else "working"


def _now_line(m: dict, events: list[dict]) -> str:
    for event in reversed(events):
        kind = event.get("type")
        if kind == "task_started":
            return f"{event.get('id')}: {event.get('title', '')}"[:200]
        if kind == "task_finished":
            return f"{event.get('id')} {event.get('status', '')}"[:200]
        if kind == "change_request_received":
            return f"new story {event.get('id')}: {str(event.get('text', '')).splitlines()[0] if event.get('text') else ''}"[:200]
        if kind == "station_started":
            return f"{event.get('station')} (attempt {event.get('attempt', 1)})"[:200]
        if kind in ("decision", "stage"):
            return str(event.get("text") or f"stage {event.get('name')}")[:200]
    return "starting"


def _by_model(events: list[dict]) -> tuple[int, list[dict]]:
    """Running totals per model (the guide wants totals since the start, not per call)."""
    calls, totals = 0, {}
    for event in events:
        if event.get("type") != "llm_usage" or event.get("status") != 200:
            continue
        calls += 1
        entry = totals.setdefault(event.get("model") or "unknown",
                                  {"model": event.get("model") or "unknown", "input_tokens": 0, "output_tokens": 0})
        entry["input_tokens"] += event.get("prompt_tokens") or 0
        out = event.get("completion_tokens_est") if event.get("usage_estimated") else event.get("completion_tokens")
        entry["output_tokens"] += out or 0
    return calls, list(totals.values())


def report_payload(m: dict, events: list[dict] | None = None, first: bool = False, repo_url: str = "") -> dict:
    """THE place to adapt to the reporting protocol: metrics (+ events) in, request body out."""
    events = events or []
    status = _status(m, events)
    stage = m.get("stage") if m.get("stage") in STAGES else "scout"
    tasks = m.get("tasks") or {}
    calls, by_model = _by_model(events)
    links = {"repo": repo_url} if repo_url else {}
    if status == "done":
        return {"type": "done", "stage": "deliver", "status": "done",
                "message": f"{m.get('status')}: {tasks.get('done', 0)}/{tasks.get('total', 0)} tasks, "
                           f"tests {m.get('tests', {}).get('passed', 0)} passed / {m.get('tests', {}).get('failed', 0)} failed",
                "progress": {"done": tasks.get("done", 0), "total": tasks.get("total", 0)},
                "tests": {"passed": m.get("tests", {}).get("passed", 0), "failed": m.get("tests", {}).get("failed", 0)},
                "human_interventions": len(m.get("human_inputs") or []),
                "usage": {"llm_calls": calls, "by_model": by_model}, **({"links": links} if links else {})}
    body = {"type": "pipeline" if first else "heartbeat", "stage": stage, "status": status,
            "now": _now_line(m, events),
            "progress": {"done": tasks.get("done", 0), "total": tasks.get("total", 0)},
            "tests": {"passed": m.get("tests", {}).get("passed", 0), "failed": m.get("tests", {}).get("failed", 0)},
            "agents_active": 1 if status == "working" else 0,
            "human_interventions": len(m.get("human_inputs") or []),
            "usage": {"llm_calls": calls, "by_model": by_model}}
    if first:
        body["stages"] = STAGES
    if links:
        body["links"] = links
    return body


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
        self._pipeline_sent = False
        self._repo = None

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
            events = self.run.log.since(0)
            m = metrics(events, self.settings, time.time(), self._tasks())
            payload = report_payload(m, events, first=not self._pipeline_sent, repo_url=self._repo_url())
            status_code, error = self._post_bounded(payload, timeout)
            ok = status_code is not None and 200 <= status_code < 300
            if ok and payload.get("type") == "pipeline":
                self._pipeline_sent = True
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

    def _repo_url(self) -> str:
        """The repo's remote URL for the `links` field (no user:password, no query)."""
        if self._repo is None:
            try:
                from v2.repo import git
                self._repo = redact_url(git(["remote", "get-url", "origin"], self.run.repo, check=False) or "")
            except Exception:
                self._repo = ""
        return self._repo if self._repo.startswith("http") else ""

    def _tasks(self):
        try:
            return load_tasks(self.run)
        except Exception:  # no plan yet
            return None

    def _post(self, payload: dict, timeout: float) -> int:
        request = urllib.request.Request(self.cfg.url, data=json.dumps(payload).encode("utf-8"), method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        auth = parse_auth_header(self.cfg.auth_header)
        if not auth:  # the team token can also live in .env / the environment as FACTORY_TOKEN
            import config
            token = config.get_env("FACTORY_TOKEN")
            auth = ("Authorization", f"Bearer {token}") if token else None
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

"""The browser dashboard: a tiny standard-library web server in front of the event log.

The page (`ui/index.html` for v1, `ui/automind.html` for AutoMind v2) polls `/api/events` once a
second and redraws everything from the events, so it shows the same picture after a refresh. The run
itself happens in a background thread (or the caller's, see `run_here`); when it needs a person, it
blocks on `self._answers` until the page posts to `/api/checkpoint`.

    GET  /                    the page (with a setup page: the setup page until a run is attached)
    GET  /setup, /live        the setup page / the live page (`automind.py ui`)
    GET  /api/state           {running, replay, approve_spec, default_request}
    GET  /api/events?since=N  {"events": [...], "run": <run number>}   ("run" only once a run exists)
    GET  /api/file?path=REL   {path, content} from the current run folder (v2: `<repo>/factory-logs/`; path checked)
    GET  /api/metrics         the run's progress numbers (v2), {} before a run
    POST /api/start           {request}            -> 202, or 409 while a run is in progress
    POST /api/checkpoint      {decision, feedback} -> 200, answers the waiting question
    POST /api/change-request  {text}               -> 202 {id} (v2), 409 when no run is in progress

With a setup page (`automind.py ui`, see `v2/setup_ui.py`):
    GET  /api/setup           the settings the page manages (never a key or the auth header)
    POST /api/setup/save      write factory.toml       POST /api/setup/key   write one key into .env
    POST /api/setup/test      one tiny model request   POST /api/setup/start queue a run for the main thread
"""
import json
import queue
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

import files
from events import EventLog
from runctx import Run

DEFAULT_REQUEST = "an expense splitter: enter who paid what, it prints who owes whom"
UI_DIR = Path(__file__).resolve().parent / "ui"
MAX_CHANGE_REQUEST_CHARS = 8000
MAX_BODY_BYTES = 64_000  # a POST body; change requests are the largest
MAX_SETUP_BODY_BYTES = 256_000  # /api/setup/*: a problem statement may be long
ANSWER_TIMEOUT_S = 600  # a blocker question nobody answers within 10 min: the run assumes and goes on
ANSWERS = {"approve_spec": ("approve", "edit", "stop"), "question": ("answered",)}


def is_env_file(name: str) -> bool:
    """`.env`, `.env.local`, `proxy.env`, ... (any case): files that may hold keys are never served."""
    name = name.lower()
    return name == ".env" or name.startswith(".env.") or name.endswith(".env")


class Dashboard:
    """Shared state between the run thread and the web server threads."""

    def __init__(self, start_run: Callable[[str, "Dashboard"], None], approve_spec: bool = False,
                 page: str = "index.html", inbox_submit: Callable[[str], str] | None = None,
                 metrics: Callable[[], dict] | None = None, setup=None):
        self.start_run = start_run
        self.approve_spec = approve_spec  # tells the page a spec approval will come
        self.page = UI_DIR / page
        self.inbox_submit = inbox_submit  # v2: stores a change request, returns its id
        self.metrics_fn = metrics         # v2: the run's progress numbers
        self.setup = setup                # `automind.py ui`: a v2.setup_ui.SetupService
        self.setup_page = UI_DIR / "setup.html"
        self.log: EventLog | None = None
        self.run_dir: Path | None = None
        self.running = False
        self.replay = False
        self.default_request = DEFAULT_REQUEST
        self.run_number = 0  # lets the page notice that a new run replaced the old one
        self._answers: queue.Queue[tuple[str, str]] = queue.Queue()
        self._waiting_for: str | None = None  # "approve_spec" or "question" while the run waits
        self._lock = threading.Lock()

    # ------------------------------------------------------------ called by the run thread

    def attach(self, run: Run) -> None:
        """Point the dashboard at a freshly created run (passed as `on_run_created`)."""
        with self._lock:
            self.log, self.run_dir = run.log, run.run_dir

    def attach_v2(self, run) -> None:
        """Point the dashboard at a v2 run (`RunV2`): its log, and files from `<repo>/factory-logs/`."""
        with self._lock:
            self.log, self.run_dir = run.log, run.factory_dir

    def attach_replay(self, log: EventLog, run_dir: Path) -> None:
        """Point the dashboard at a recorded run folder (read-only) for replay mode."""
        request_file = run_dir / "01-request.md"
        with self._lock:
            self.log, self.run_dir, self.replay = log, run_dir, True
            if request_file.is_file():
                self.default_request = request_file.read_text(encoding="utf-8").strip()

    def checkpoint(self, spec: str) -> tuple[str, str]:
        """Spec approval: wait for the page to answer approve / edit / stop."""
        return self._wait_for_answer("approve_spec")

    def ask_human(self, question: str) -> str | None:
        """Blocker question: wait for the page to send an answer; None when nobody answers in ANSWER_TIMEOUT_S."""
        answer = self._wait_for_answer("question", ANSWER_TIMEOUT_S)
        return None if answer is None else answer[1]

    def _wait_for_answer(self, kind: str, timeout: float | None = None) -> tuple[str, str] | None:
        """The page's (decision, feedback); None after `timeout` seconds without one (None: wait forever)."""
        with self._lock:
            self._waiting_for = kind
        try:
            return self._answers.get(timeout=timeout)  # answer() clears _waiting_for when it accepts
        except queue.Empty:
            with self._lock:
                if self._waiting_for == kind:
                    self._waiting_for = None  # a late answer gets 409 instead of being queued for nobody
                    return None
            return self._answers.get()  # answer() accepted it in the same instant

    # ------------------------------------------------------------ called by the web server

    def start(self, request: str) -> bool:
        """Start a run in the background. False if one is already running."""
        if not self._claim():
            return False
        threading.Thread(target=self._run, args=(request,), daemon=True).start()
        return True

    def run_here(self, request: str) -> bool:
        """Like `start`, but run in the caller's thread, so Ctrl+C reaches the run (AutoMind's CLI)."""
        if not self._claim():
            return False
        self._run(request)
        return True

    def _claim(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.run_number += 1
            self.log, self.run_dir = None, None  # the old run disappears until the new one attaches
        return True

    def _run(self, request: str) -> None:
        try:
            self.start_run(request, self)
        except Exception as error:  # the run already logged it; keep the dashboard serving
            print(f"run stopped with an error: {type(error).__name__}: {error}", file=sys.stderr)
        finally:
            with self._lock:
                self.running = False
                self._waiting_for = None

    def answer(self, decision: str, feedback: str) -> tuple[int, dict]:
        """Hand the person's answer to the waiting run: (HTTP status, body)."""
        with self._lock:
            kind = self._waiting_for
            if kind is None:
                return 409, {"error": "nothing is waiting for an answer"}
            if decision not in ANSWERS[kind]:
                return 400, {"error": f"decision must be one of {', '.join(ANSWERS[kind])}"}
            self._waiting_for = None  # exactly one answer per question, even with two tabs open
            self._answers.put((decision, feedback))
        return 200, {"ok": True}

    def events_since(self, n: int) -> dict:
        with self._lock:
            log, number = self.log, self.run_number
        if log is None:
            return {"events": []}
        return {"events": log.since(n), "run": number}

    def read_file(self, rel_path: str) -> tuple[int, dict]:
        """(HTTP status, body) for a file in the current run folder."""
        with self._lock:
            run_dir = self.run_dir
        if run_dir is None:
            return 404, {"error": "no run yet"}
        try:
            path = files.safe_path(run_dir, rel_path)
        except ValueError as error:
            return 400, {"error": str(error)}
        if not path.resolve().is_relative_to(run_dir.resolve()):  # e.g. a symlink pointing out of the folder
            return 400, {"error": f"path leaves the run folder: {rel_path}"}
        if is_env_file(path.name):
            return 403, {"error": "environment files are never shown"}
        if not path.is_file():
            return 404, {"error": f"not found: {rel_path}"}
        data = path.read_bytes()
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            content = f"(binary file, {len(data):,} bytes, not shown)"
        return 200, {"path": rel_path, "content": content}

    def change_request(self, text: str) -> tuple[int, dict]:
        """(HTTP status, body) for a change request typed on the page (v2)."""
        text = text.strip()
        if not text:
            return 400, {"error": "please type a change request"}
        if len(text) > MAX_CHANGE_REQUEST_CHARS:
            return 400, {"error": f"a change request may be at most {MAX_CHANGE_REQUEST_CHARS} characters"}
        with self._lock:
            live = self.running and self.log is not None and not self.replay
        if not live or self.inbox_submit is None:
            return 409, {"error": "no run is in progress to take a change request"}
        try:
            return 202, {"id": self.inbox_submit(text)}
        except Exception as error:  # the page gets a JSON error instead of a dropped connection
            return 500, {"error": f"could not store the change request: {type(error).__name__}: {error}"}

    def metrics(self) -> dict:
        """The run's progress numbers (v2); {} before a run is attached."""
        with self._lock:
            attached = self.log is not None
        return self.metrics_fn() if attached and self.metrics_fn else {}

    def state(self) -> dict:
        return {"running": self.running, "replay": self.replay, "approve_spec": self.approve_spec,
                "default_request": self.default_request, "setup": self.setup is not None}

    def root_page(self) -> Path:
        """`/`: the setup page until a run is attached (when there is one), then the live page."""
        with self._lock:
            attached = self.log is not None or self.running
        return self.setup_page if self.setup is not None and not attached else self.page

    def setup_post(self, path: str, body: dict) -> tuple[int, dict]:
        """(HTTP status, body) for POST /api/setup/<action>."""
        if path == "/api/setup/save":
            return self.setup.save(body)
        if path == "/api/setup/key":
            return self.setup.save_key(body)
        if path == "/api/setup/test":
            return self.setup.test_connection()
        if path == "/api/setup/start":
            return self.setup.request_start(body, run_active=self.running)
        return 404, {"error": "not found"}

    def serve(self, host: str, port: int) -> ThreadingHTTPServer:
        """Start the web server in a daemon thread and return it. Port 0 picks a free port."""
        server = _Server((host, port), _Handler)
        server.dashboard = self
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let a second factory silently share the port.
    allow_reuse_address = sys.platform != "win32"
    dashboard: Dashboard


class _Handler(BaseHTTPRequestHandler):
    """Translates HTTP requests into Dashboard calls."""

    server: _Server

    def _local_origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _from_this_page(self, post: bool) -> bool:
        """Refuse requests that other websites could make through the person's browser.

        A wrong Host header means DNS rebinding; a foreign Origin means another site's page.
        """
        if self.headers.get("Host", "") not in self._local_origins():
            return False
        origin = self.headers.get("Origin")
        return not (post and origin is not None
                    and origin not in {"http://" + o for o in self._local_origins()})

    def do_GET(self) -> None:
        if not self._from_this_page(post=False):
            return self._json(403, {"error": "only this machine's dashboard page may call the factory"})
        url = urlparse(self.path)
        query = parse_qs(url.query)
        dash = self.server.dashboard
        if url.path == "/":
            self._send(200, dash.root_page().read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/live":
            self._send(200, dash.page.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/setup" and dash.setup is not None:
            self._send(200, dash.setup_page.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/setup" and dash.setup is not None:
            self._json(200, dash.setup.view(run_active=dash.running))
        elif url.path == "/api/state":
            self._json(200, dash.state())
        elif url.path == "/api/events":
            since = query.get("since", ["0"])[0]
            self._json(200, dash.events_since(int(since) if since.isdigit() else 0))
        elif url.path == "/api/file":
            self._json(*dash.read_file(query.get("path", [""])[0]))
        elif url.path == "/api/metrics":
            self._json(200, dash.metrics())
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        dash = self.server.dashboard
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        limit = MAX_SETUP_BODY_BYTES if self.path.startswith("/api/setup/") else MAX_BODY_BYTES
        if not 0 <= length <= limit:
            self.close_connection = True
            return self._json(413, {"error": f"send at most {limit} bytes"})
        raw = self.rfile.read(length)  # read first, so a refusal below never resets the connection
        if not self._from_this_page(post=True):
            return self._json(403, {"error": "only this machine's dashboard page may call the factory"})
        # Plain forms and text/plain posts from other sites skip the browser's CORS check; JSON does not.
        if self.headers.get_content_type() != "application/json":
            return self._json(415, {"error": "send JSON (Content-Type: application/json)"})
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            return self._json(400, {"error": "body must be JSON"})
        if not isinstance(body, dict):
            return self._json(400, {"error": "body must be a JSON object"})

        if self.path == "/api/start":
            request = str(body.get("request", "")).strip()
            if not request:
                return self._json(400, {"error": "please type a request"})
            if not dash.start(request):
                return self._json(409, {"error": "a run is already in progress"})
            return self._json(202, {"started": True})
        if self.path == "/api/checkpoint":
            return self._json(*dash.answer(str(body.get("decision", "")), str(body.get("feedback", ""))))
        if self.path == "/api/change-request":
            return self._json(*dash.change_request(str(body.get("text", ""))))
        if self.path.startswith("/api/setup/") and dash.setup is not None:
            return self._json(*dash.setup_post(self.path, body))
        return self._json(404, {"error": "not found"})

    def _json(self, status: int, body: dict) -> None:
        self._send(status, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _send(self, status: int, data: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        pass  # keep the terminal for factory events, not one line per poll

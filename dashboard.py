"""The browser dashboard: a tiny standard-library web server in front of the event log.

The page (`ui/index.html`) polls `/api/events` once a second and redraws everything from
the events, so it shows the same picture after a refresh. The run itself happens in a
background thread; when it needs a person, it blocks on `self._answers` until the page
posts to `/api/checkpoint`.

    GET  /                    the page
    GET  /api/state           {running, replay, approve_spec, default_request}
    GET  /api/events?since=N  {"events": [...], "run": <run number>}   ("run" only once a run exists)
    GET  /api/file?path=REL   {path, content} from the current run folder (path checked)
    POST /api/start           {request}            -> 202, or 409 while a run is in progress
    POST /api/checkpoint      {decision, feedback} -> 200, answers the waiting question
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
INDEX_HTML = Path(__file__).resolve().parent / "ui" / "index.html"


class Dashboard:
    """Shared state between the run thread and the web server threads."""

    def __init__(self, start_run: Callable[[str, "Dashboard"], None], approve_spec: bool = False):
        self.start_run = start_run
        self.approve_spec = approve_spec  # tells the page a spec approval will come
        self.log: EventLog | None = None
        self.run_dir: Path | None = None
        self.running = False
        self.replay = False
        self.run_number = 0  # lets the page notice that a new run replaced the old one
        self._answers: queue.Queue[tuple[str, str]] = queue.Queue()
        self._lock = threading.Lock()

    # ------------------------------------------------------------ called by the run thread

    def attach(self, run: Run) -> None:
        """Point the dashboard at a freshly created run (passed as `on_run_created`)."""
        with self._lock:
            self.log, self.run_dir = run.log, run.run_dir

    def checkpoint(self, spec: str) -> tuple[str, str]:
        """Spec approval: wait for the page to answer approve / edit / stop."""
        return self._answers.get()

    def ask_human(self, question: str) -> str:
        """Blocker question: wait for the page to send an answer."""
        decision, feedback = self._answers.get()
        return feedback

    # ------------------------------------------------------------ called by the web server

    def start(self, request: str) -> bool:
        """Start a run in the background. False if one is already running."""
        with self._lock:
            if self.running:
                return False
            self.running = True
            self.run_number += 1
            self.log = None  # the old run's events disappear until the new run attaches
        while not self._answers.empty():  # forget answers nobody was waiting for
            self._answers.get_nowait()
        threading.Thread(target=self._run, args=(request,), daemon=True).start()
        return True

    def _run(self, request: str) -> None:
        try:
            self.start_run(request, self)
        except Exception as error:  # the run already logged it; keep the dashboard serving
            print(f"run stopped with an error: {type(error).__name__}: {error}", file=sys.stderr)
        finally:
            self.running = False

    def answer(self, decision: str, feedback: str) -> None:
        self._answers.put((decision, feedback))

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
        if not path.is_file():
            return 404, {"error": f"not found: {rel_path}"}
        data = path.read_bytes()
        try:
            content = data.decode("utf-8")
        except UnicodeDecodeError:
            content = f"(binary file, {len(data):,} bytes, not shown)"
        return 200, {"path": rel_path, "content": content}

    def state(self) -> dict:
        return {"running": self.running, "replay": self.replay,
                "approve_spec": self.approve_spec, "default_request": DEFAULT_REQUEST}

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

    def do_GET(self) -> None:
        url = urlparse(self.path)
        query = parse_qs(url.query)
        dash = self.server.dashboard
        if url.path == "/":
            self._send(200, INDEX_HTML.read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/state":
            self._json(200, dash.state())
        elif url.path == "/api/events":
            since = query.get("since", ["0"])[0]
            self._json(200, dash.events_since(int(since) if since.isdigit() else 0))
        elif url.path == "/api/file":
            self._json(*dash.read_file(query.get("path", [""])[0]))
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        dash = self.server.dashboard
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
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
            dash.answer(str(body.get("decision", "")), str(body.get("feedback", "")))
            return self._json(200, {"ok": True})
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

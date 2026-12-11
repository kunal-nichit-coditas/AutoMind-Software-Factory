"""A stand-in for the buildathon's central server, for rehearsals.

    python tools/mock_report_server.py [--port 9900] [--host 127.0.0.1] [--out mock_reports.jsonl]

POST any path with a JSON body to store a report. GET / shows the latest report per team (auto
refreshing); GET /api/reports returns every stored report as JSON.
"""
import argparse
import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COLUMNS = ("team", "status", "stage", "current_task", "tasks", "commits", "tests", "cost_usd", "elapsed_s")


def make_server(host: str, port: int, out: Path | None) -> ThreadingHTTPServer:
    """A server whose `.reports` list holds every payload received (and `out` mirrors it as JSONL)."""
    server = ThreadingHTTPServer((host, port), Handler)
    server.reports = []
    server.out = out
    server.lock = threading.Lock()
    return server


def render_page(reports: list[dict]) -> str:
    latest = {}
    for report in reports:
        latest[str(report.get("team", "?"))] = report
    head = "".join(f"<th>{html.escape(c)}</th>" for c in COLUMNS)
    rows = "".join("<tr>" + "".join(f"<td>{html.escape(_cell(r.get(c)))}</td>" for c in COLUMNS) + "</tr>"
                   for r in latest.values())
    return ("<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5><title>Reports</title>"
            "<style>body{font-family:sans-serif}td,th{border:1px solid #ccc;padding:4px 8px}</style>"
            f"<h1>Latest report per team ({len(reports)} received)</h1><table><tr>{head}</tr>{rows}</table>")


def _cell(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) if value is not None else ""


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            payload = json.loads(body)
        except (ValueError, TypeError):
            return self._send(400, "text/plain", b"bad json")
        with self.server.lock:
            self.server.reports.append(payload)
            if self.server.out is not None:
                with open(self.server.out, "a", encoding="utf-8", newline="\n") as f:
                    f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._send(200, "application/json", b'{"ok": true}')

    def do_GET(self):
        with self.server.lock:
            reports = list(self.server.reports)
        if self.path.startswith("/api/reports"):
            return self._send(200, "application/json", json.dumps(reports).encode("utf-8"))
        self._send(200, "text/html; charset=utf-8", render_page(reports).encode("utf-8"))

    def _send(self, code: int, content_type: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # quiet
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=9900)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--out", default="mock_reports.jsonl")
    args = parser.parse_args()
    server = make_server(args.host, args.port, Path(args.out))
    print(f"Mock report server on http://{args.host}:{server.server_address[1]}/  (saving to {args.out})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

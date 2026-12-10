"""A local HTTP proxy between Aider/Ask and the model providers.

Clients talk to http://127.0.0.1:<port>/<role>/v1/...; the proxy swaps in the real API key,
forwards to the role's upstream, passes the answer back unchanged, and records token usage.
"""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

import config
from events import EventLog
from v2.settings import ModelRole

UPSTREAM_TIMEOUT_S = 600


class UsageProxy:
    def __init__(self, roles: dict[str, ModelRole], log: EventLog,
                 key_lookup: Callable[[str], str | None] = config.get_env):
        self.roles = roles
        self.log = log
        self.key_lookup = key_lookup
        self._server: ThreadingHTTPServer | None = None

    def start(self) -> None:
        """Listen on 127.0.0.1 (random free port) in a daemon thread."""
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self):
                proxy._forward(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def url_for(self, role: str) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/{role}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # -- request handling ---------------------------------------------------

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        parts = handler.path.split("/", 3)  # ["", role, "v1", rest]
        role_name = parts[1] if len(parts) > 1 else ""
        role = self.roles.get(role_name)
        if role is None or len(parts) < 4 or parts[2] != "v1":
            return self._reply(handler, 404, {"error": f"unknown role or path: {handler.path}"})
        key = self.key_lookup(role.key_env)
        if not key:
            return self._reply(handler, 500, {"error": f"missing API key: set {role.key_env}"})

        length = int(handler.headers.get("Content-Length") or 0)
        body = handler.rfile.read(length) if length else b""
        request_json = _parse_json(body)
        headers = {"Authorization": f"Bearer {key}"}
        if handler.headers.get("Content-Type"):
            headers["Content-Type"] = handler.headers["Content-Type"]
        url = f"{role.base_url.rstrip('/')}/{parts[3]}"
        request = urllib.request.Request(url, data=body or None, headers=headers, method=handler.command)

        started = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT_S) as response:
                status, data, content_type = response.status, response.read(), response.headers.get("Content-Type")
        except urllib.error.HTTPError as error:
            status, data, content_type = error.code, error.read(), error.headers.get("Content-Type")
        except OSError as error:
            return self._reply(handler, 502, {"error": f"upstream unreachable: {error}"})
        seconds = round(time.monotonic() - started, 2)

        self._record(role_name, request_json, data, status, seconds)
        handler.send_response(status)
        handler.send_header("Content-Type", content_type or "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _record(self, role: str, request_json, data: bytes, status: int, seconds: float) -> None:
        """Emit one llm_usage event; tokens are None when unknown (errors, streaming)."""
        response_json = _parse_json(data)
        usage = response_json.get("usage") if isinstance(response_json, dict) else None
        streaming = isinstance(request_json, dict) and request_json.get("stream") is True
        if status == 200 and not streaming and not isinstance(usage, dict):
            return  # not a completion (e.g. a models listing)
        counted = status == 200 and not streaming
        model = (response_json or {}).get("model") if isinstance(response_json, dict) else None
        if not model and isinstance(request_json, dict):
            model = request_json.get("model")
        self.log.emit(
            "llm_usage", role=role, model=model, status=status, seconds=seconds,
            prompt_tokens=usage.get("prompt_tokens") if counted else None,
            completion_tokens=usage.get("completion_tokens") if counted else None,
        )

    @staticmethod
    def _reply(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)


def _parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except ValueError:
        return None

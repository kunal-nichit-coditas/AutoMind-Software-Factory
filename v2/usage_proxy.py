"""A local HTTP proxy between Aider/Ask and the model providers.

Clients talk to http://127.0.0.1:<port>/<role>/v1/...; the proxy swaps in the real API key,
forwards to the role's upstream, passes the answer back unchanged, and records token usage.
"""
import http.client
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
USER_AGENT = "AutoMind-Factory/2"  # urllib's default is rejected by some providers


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
        if self._server is None:
            raise RuntimeError("proxy not started")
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
        counts_usage = "completions" in parts[3].split("?")[0]  # ignore e.g. GET /models

        key = self.key_lookup(role.key_env)
        if not key:
            self._record_failure(counts_usage, role_name, None, 500, 0.0)
            return self._reply(handler, 500, {"error": f"missing API key: set {role.key_env}"})

        raw_length = handler.headers.get("Content-Length")
        if raw_length is None and handler.headers.get("Transfer-Encoding"):
            return self._reply(handler, 411, {"error": "Content-Length required (chunked bodies are not supported)"})
        try:
            length = int(raw_length or 0)
            if length < 0:
                raise ValueError
        except ValueError:
            return self._reply(handler, 400, {"error": "bad Content-Length"})
        body = handler.rfile.read(length) if length else b""
        request_json = _parse_json(body)
        headers = {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
        if handler.headers.get("Content-Type"):
            headers["Content-Type"] = handler.headers["Content-Type"]
        url = f"{role.base_url.rstrip('/')}/{parts[3]}"
        request = urllib.request.Request(url, data=body or None, headers=headers, method=handler.command)

        started = time.monotonic()
        try:
            try:
                with urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT_S) as response:
                    status, data, content_type = response.status, response.read(), response.headers.get("Content-Type")
            except urllib.error.HTTPError as error:
                status, data, content_type = error.code, error.read(), error.headers.get("Content-Type")
        except (OSError, http.client.HTTPException) as error:
            seconds = round(time.monotonic() - started, 2)
            self._record_failure(counts_usage, role_name, request_json, 502, seconds)
            return self._reply(handler, 502, {"error": f"upstream unreachable: {error}"})
        seconds = round(time.monotonic() - started, 2)

        if counts_usage:
            self._record(role_name, request_json, data, status, seconds)
        handler.send_response(status)
        handler.send_header("Content-Type", content_type or "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    def _record_failure(self, counts_usage: bool, role: str, request_json, status: int, seconds: float) -> None:
        """A call that never got an upstream answer: still visible as an llm_usage event."""
        if not counts_usage:
            return
        model = request_json.get("model") if isinstance(request_json, dict) else None
        self.log.emit("llm_usage", role=role, model=model, status=status, seconds=seconds,
                      prompt_tokens=None, completion_tokens=None)

    def _record(self, role: str, request_json, data: bytes, status: int, seconds: float) -> None:
        """Emit one llm_usage event; tokens are None when unknown (errors, streaming)."""
        response_json = _parse_json(data)
        usage = response_json.get("usage") if isinstance(response_json, dict) else None
        streaming = isinstance(request_json, dict) and request_json.get("stream") is True
        counted = status == 200 and not streaming and isinstance(usage, dict)
        model = response_json.get("model") if isinstance(response_json, dict) else None
        if not model and isinstance(request_json, dict):
            model = request_json.get("model")
        extra = {}
        if counted:  # some open-weight endpoints report ~1 completion token for long replies: estimate instead
            content = _reply_content(response_json)
            completion = usage.get("completion_tokens")
            if isinstance(completion, int) and completion < 5 and len(content) > 200:
                extra = {"completion_tokens_est": len(content) // 4, "usage_estimated": True}
        self.log.emit(
            "llm_usage", role=role, model=model, status=status, seconds=seconds,
            prompt_tokens=usage.get("prompt_tokens") if counted else None,
            completion_tokens=usage.get("completion_tokens") if counted else None,
            **extra,
        )

    @staticmethod
    def _reply(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)


def _reply_content(response_json) -> str:
    """The first choice's text, or "" when the response has no such field."""
    try:
        return response_json["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def _parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except ValueError:
        return None

"""Usage proxy tests: a local fake upstream, no network."""
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import llm
from events import EventLog
from v2.llm_roles import make_role_ask
from v2.settings import ModelRole
from v2.usage_proxy import UsageProxy

REAL_KEY = "real-secret-key-123"


class FakeUpstream:
    """Records requests; replies with `status` and `body`."""

    def __init__(self, status=200, body=None):
        self.status = status
        self.body = body if body is not None else {
            "model": "fake-model-x",
            "choices": [{"message": {"content": "hello there"}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 7},
        }
        self.seen = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                outer.seen.append({"path": self.path, "auth": self.headers.get("Authorization"),
                                   "agent": self.headers.get("User-Agent"),
                                   "body": self.rfile.read(length)})
                data = json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def setup():
    upstream = FakeUpstream()
    log = EventLog(None, echo=False)
    roles = {"coder": ModelRole(base_url=upstream.base_url, model="m", key_env="CODER_KEY")}
    proxy = UsageProxy(roles, log, key_lookup=lambda name: REAL_KEY if name == "CODER_KEY" else None)
    proxy.start()
    yield upstream, log, proxy
    proxy.stop()
    upstream.close()


def test_ask_roundtrip_counts_tokens_and_swaps_key(setup):
    upstream, log, proxy = setup
    ask = make_role_ask(proxy, "coder", "m")
    assert ask("plan", "sys", "hi") == "hello there"
    usage = [e for e in log.since(0) if e["type"] == "llm_usage"]
    assert len(usage) == 1
    assert usage[0]["role"] == "coder" and usage[0]["model"] == "fake-model-x"
    assert usage[0]["prompt_tokens"] == 11 and usage[0]["completion_tokens"] == 7
    assert usage[0]["status"] == 200
    assert upstream.seen[0]["auth"] == f"Bearer {REAL_KEY}"
    assert upstream.seen[0]["path"] == "/v1/chat/completions"
    assert "via-proxy" not in upstream.seen[0]["auth"]
    assert b"via-proxy" not in upstream.seen[0]["body"]
    assert upstream.seen[0]["agent"] == "AutoMind-Factory/2"
    assert REAL_KEY not in json.dumps(log.since(0))


def test_rate_limit_becomes_ratelimited(setup):
    upstream, log, proxy = setup
    upstream.status = 429
    upstream.body = {"error": {"message": "slow down"}}
    with pytest.raises(llm.RateLimited):
        make_role_ask(proxy, "coder", "m")("plan", "s", "p")
    failed = [e for e in log.since(0) if e["type"] == "llm_usage"]
    assert failed[0]["status"] == 429 and failed[0]["prompt_tokens"] is None


def test_unknown_role_is_404(setup):
    _, _, proxy = setup
    request = urllib.request.Request(proxy.url_for("nope") + "/chat/completions", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request)
    assert error.value.code == 404


def test_missing_key_is_500_naming_env_var_only():
    log = EventLog(None, echo=False)
    roles = {"coder": ModelRole(base_url="http://127.0.0.1:1/v1", model="m", key_env="NO_SUCH_KEY")}
    proxy = UsageProxy(roles, log, key_lookup=lambda name: None)
    proxy.start()
    try:
        request = urllib.request.Request(proxy.url_for("coder") + "/chat/completions", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 500
        assert "NO_SUCH_KEY" in error.value.read().decode()
    finally:
        proxy.stop()


def test_streaming_request_forwarded_with_unknown_tokens(setup):
    upstream, log, proxy = setup
    body = json.dumps({"model": "m", "stream": True}).encode()
    request = urllib.request.Request(proxy.url_for("coder") + "/chat/completions?x=1", data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(request).read()
    assert json.loads(upstream.seen[0]["body"]) == {**json.loads(body), "max_tokens": 32000}  # only the cap added
    assert upstream.seen[0]["path"] == "/v1/chat/completions?x=1"
    usage = [e for e in log.since(0) if e["type"] == "llm_usage"][0]
    assert usage["prompt_tokens"] is None and usage["completion_tokens"] is None


def test_concurrent_requests_each_counted(setup):
    _, log, proxy = setup
    ask = make_role_ask(proxy, "coder", "m")
    threads = [threading.Thread(target=ask, args=("s", "sys", "hi")) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len([e for e in log.since(0) if e["type"] == "llm_usage"]) == 5


def test_unreachable_upstream_is_502_and_logged():
    log = EventLog(None, echo=False)
    closed = FakeUpstream()
    closed.close()
    roles = {"coder": ModelRole(base_url=closed.base_url, model="m", key_env="K")}
    proxy = UsageProxy(roles, log, key_lookup=lambda name: REAL_KEY)
    proxy.start()
    try:
        request = urllib.request.Request(proxy.url_for("coder") + "/chat/completions", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(request)
        assert error.value.code == 502
    finally:
        proxy.stop()
    usage = [e for e in log.since(0) if e["type"] == "llm_usage"]
    assert usage[0]["status"] == 502 and usage[0]["prompt_tokens"] is None


def test_missing_key_logged_and_non_completion_paths_silent(setup):
    _, log, proxy = setup
    proxy.key_lookup = lambda name: None
    request = urllib.request.Request(proxy.url_for("coder") + "/chat/completions", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(request)
    assert [e["status"] for e in log.since(0) if e["type"] == "llm_usage"] == [500]
    with pytest.raises(urllib.error.HTTPError):  # 500 again, but on /models: no usage event
        urllib.request.urlopen(proxy.url_for("coder") + "/models")
    assert len(log.since(0)) == 1


def test_url_for_before_start_raises():
    proxy = UsageProxy({}, EventLog(None, echo=False))
    with pytest.raises(RuntimeError, match="proxy not started"):
        proxy.url_for("coder")


# -- open-weight hardening (Task 15) ------------------------------------------

def test_ask_strips_inline_reasoning(setup):
    upstream, log, proxy = setup
    upstream.body = {"choices": [{"message": {"content": "<thought>x</thought>\nVERDICT: APPROVE"}}],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 9}}
    assert make_role_ask(proxy, "coder", "m")("review", "s", "p") == "VERDICT: APPROVE"


def test_ask_uses_role_timeout(setup):
    _, _, proxy = setup
    proxy.roles["coder"].timeout_s = 123
    import v2.llm_roles as roles_module
    seen = {}
    real = roles_module.openai.OpenAI
    roles_module.openai.OpenAI = lambda **kw: seen.update(kw) or real(**kw)
    try:
        make_role_ask(proxy, "coder", "m")
    finally:
        roles_module.openai.OpenAI = real
    assert seen["timeout"] == 123


def test_usage_estimated_when_completion_tokens_implausible(setup):
    upstream, log, proxy = setup
    upstream.body = {"choices": [{"message": {"content": "y" * 400}}],
                     "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
    make_role_ask(proxy, "coder", "m")("s", "sys", "hi")
    usage = [e for e in log.since(0) if e["type"] == "llm_usage"][0]
    assert usage["completion_tokens"] == 1
    assert usage["completion_tokens_est"] == 100 and usage["usage_estimated"] is True


def test_usage_not_estimated_when_plausible(setup):
    _, log, proxy = setup
    make_role_ask(proxy, "coder", "m")("s", "sys", "hi")
    usage = [e for e in log.since(0) if e["type"] == "llm_usage"][0]
    assert "usage_estimated" not in usage


def test_503_becomes_overloaded_then_succeeds(setup):
    upstream, log, proxy = setup
    ask = make_role_ask(proxy, "coder", "m")
    upstream.status = 503
    upstream.body = {"error": {"message": "high demand"}}
    with pytest.raises(llm.Overloaded):
        ask("plan", "s", "p")
    upstream.status = 200
    upstream.body = {"choices": [{"message": {"content": "fine"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    assert ask("plan", "s", "p") == "fine"


def test_400_is_not_retryable(setup):
    import openai
    upstream, _, proxy = setup
    upstream.status = 400
    upstream.body = {"error": {"message": "bad"}}
    with pytest.raises(openai.BadRequestError):
        make_role_ask(proxy, "coder", "m")("plan", "s", "p")


def test_connection_error_becomes_overloaded():
    log = EventLog(None, echo=False)
    roles = {"coder": ModelRole(base_url="http://127.0.0.1:1/v1", model="m", key_env="K")}
    proxy = UsageProxy(roles, log, key_lookup=lambda name: "k")  # upstream unreachable -> proxy answers 502
    proxy.start()
    try:
        with pytest.raises(llm.Overloaded):
            make_role_ask(proxy, "coder", "m")("plan", "s", "p")
    finally:
        proxy.stop()

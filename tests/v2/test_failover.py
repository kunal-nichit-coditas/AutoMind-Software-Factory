"""Provider failover tests (Task 16): fake upstream servers on port 0, no network."""
import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import llm
from events import EventLog, format_event
from v2.llm_roles import make_role_ask
from v2.metrics import metrics
from v2.reporter import report_payload
from v2.settings import ModelRole, Settings, load_settings
from v2.usage_proxy import UsageProxy, classify

KEYS = {"PRIMARY_KEY": "secret-primary-111", "BACKUP_KEY": "secret-backup-222", "THIRD_KEY": "secret-third-333"}
OK_BODY = {"model": "served", "choices": [{"message": {"content": "hello"}}],
           "usage": {"prompt_tokens": 3, "completion_tokens": 2}}


class Upstream:
    """A fake provider: replies from `script` (status, body, headers) in order, then `OK_BODY`."""

    def __init__(self, script=()):
        self.script = list(script)
        self.delay = 0.0  # seconds to wait before answering (to provoke timeouts)
        self.seen = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                with outer.lock:
                    outer.seen.append({"auth": self.headers.get("Authorization"), "body": json.loads(body or b"{}")})
                    status, reply, headers = outer.script.pop(0) if outer.script else (200, OK_BODY, {})
                time.sleep(outer.delay)
                data = json.dumps(reply).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except OSError:  # the proxy gave up waiting (timeout tests)
                    pass

            do_GET = do_POST

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def pair():
    """A coder role with a primary and one backup provider; returns (primary, backup, log, proxy)."""
    primary, backup = Upstream(), Upstream()
    log = EventLog(None, echo=False)
    chain = [ModelRole(primary.base_url, "primary-model", "PRIMARY_KEY", name="gemma"),
             ModelRole(backup.base_url, "backup-model", "BACKUP_KEY", name="groq")]
    proxy = UsageProxy({"coder": chain}, log, key_lookup=KEYS.get)
    proxy.retry_delays = (0.01, 0.01)
    proxy.start()
    yield primary, backup, log, proxy
    proxy.stop()
    primary.close()
    backup.close()


def of(log, kind):
    return [e for e in log.since(0) if e["type"] == kind]


def post(proxy, role="coder", body=None):
    data = json.dumps(body or {"model": "primary-model", "messages": []}).encode()
    request = urllib.request.Request(proxy.url_for(role) + "/chat/completions", data=data,
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request) as response:
        return response.status, json.loads(response.read())


# -- classify: one pure function, one case per provider shape ------------------

def test_classify_ok_and_pass_through():
    assert classify(200, {}, json.dumps(OK_BODY)) == "ok"
    assert classify(400, {}, '{"error": {"message": "bad request"}}') == "fail"
    assert classify(404, {}, "") == "fail"


def test_classify_groq_per_day_is_switch_and_per_minute_is_retry():
    per_day = '{"error":{"message":"Rate limit reached for model `qwen` on tokens per day (TPD): Limit 500000"}}'
    per_minute = '{"error":{"message":"Rate limit reached on tokens per minute (TPM): Limit 6000"}}'
    assert classify(429, {"retry-after": "12"}, per_day) == "switch"
    assert classify(429, {"retry-after": "12"}, per_minute) == "retry"


def test_classify_openrouter_402_and_200_with_error():
    assert classify(402, {}, '{"error":{"code":402,"message":"Insufficient credits"}}') == "switch"
    assert classify(200, {}, '{"error":{"code":402,"message":"payment required"}}') == "switch"
    assert classify(200, {}, '{"error":{"code":502,"message":"provider returned error"}}') == "retry"
    assert classify(200, {}, '{"error":{"code":400,"message":"bad"}}') == "fail"


def test_classify_groq_tpm_ignores_the_unrelated_requests_reset():
    body = '{"error":{"message":"Rate limit reached on tokens per minute (TPM). Please try again in 8s."}}'
    headers = {"retry-after": "8", "x-ratelimit-reset-requests": "6m40s", "x-ratelimit-reset-tokens": "8s"}
    assert classify(429, headers, body) == "retry"
    del headers["retry-after"]
    assert classify(429, headers, body) == "retry"  # the tokens reset matches the body


def test_classify_gemini_per_minute_retries_and_per_day_switches():
    def gemini(quota_id, delay):
        return json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED",
                                     "message": "You exceeded your current quota.",
                                     "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
                                                  "violations": [{"quotaId": quota_id}]},
                                                 {"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                  "retryDelay": delay}]}})
    assert classify(429, {}, gemini("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "21s")) == "retry"
    assert classify(429, {}, gemini("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "21s")) == "switch"
    assert classify(429, {}, gemini("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "90s")) == "switch"


def test_classify_openrouter_free_per_minute_retries():
    body = '{"error":{"message":"Rate limit exceeded: free-models-per-min. ","code":429}}'
    assert classify(429, {"X-RateLimit-Reset": "20"}, body) == "retry"
    assert classify(429, {}, body.replace("per-min", "per-day")) == "switch"


def test_classify_gemini_resource_exhausted_quota_failure():
    body = json.dumps([{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "Too many",
                                  "details": [{"@type": "type.googleapis.com/google.rpc.QuotaFailure"}]}}])
    assert classify(429, {}, body) == "switch"
    assert classify(429, {}, '{"error":{"status":"RESOURCE_EXHAUSTED","message":"busy"}}') == "retry"


def test_classify_ollama_429_and_server_errors_retry():
    assert classify(429, {}, '{"error":"server busy, please try again"}') == "retry"
    for status in (408, 500, 502, 503, 504):
        assert classify(status, {}, "") == "retry"


def test_classify_long_reset_header_is_switch():
    assert classify(429, {"Retry-After": "3600"}, "") == "switch"
    assert classify(429, {"x-ratelimit-reset-tokens": "7m30s"}, "") == "switch"
    assert classify(429, {"Retry-After": "20"}, "") == "retry"


# -- settings -------------------------------------------------------------------

TOML = '''
[providers.gemma]
base_url = "http://g/v1"
model = "gemma-4-31b-it"
key_env = "PRIMARY_KEY"
timeout_s = 900

[providers.groq]
base_url = "http://q/v1"
model = "qwen"
key_env = "BACKUP_KEY"
price_in_per_m = 1.0

[providers.openrouter]
base_url = "http://o/v1"
model = "free"
key_env = "MISSING_KEY"

[models.default]
provider = "gemma"
fallbacks = ["groq", "openrouter"]

[models.coder]
provider = "groq"
edit_format = "whole"

[models.reviewer]
base_url = "http://inline/v1"
model = "r"
key_env = "PRIMARY_KEY"
'''


def test_settings_chain_and_missing_key_skip(tmp_path):
    path = tmp_path / "factory.toml"
    path.write_text(TOML, encoding="utf-8")
    s = load_settings(path)
    assert s.role("planner").name == "gemma" and s.role("planner").timeout_s == 900  # back-compat: the primary
    assert [p.name for p in s.chain("planner")] == ["gemma", "groq", "openrouter"]
    assert [p.name for p in s.chain("planner", key_lookup=KEYS.get)] == ["gemma", "groq"]
    assert s.role("coder").name == "groq" and s.role("coder").edit_format == "whole"
    assert [p.name for p in s.chain("coder")] == ["groq"]  # its own table, no fallbacks listed
    assert [p.name for p in s.chain("reviewer")] == ["reviewer"]  # inline config: named after the role
    assert s.providers["groq"].price_in_per_m == 1.0


def test_settings_unknown_provider_is_an_error(tmp_path):
    path = tmp_path / "factory.toml"
    path.write_text('[models.default]\nprovider = "nope"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="nope"):
        load_settings(path)


# -- proxy behaviour ----------------------------------------------------------------

def test_402_switches_and_request_succeeds_on_backup_with_model_rewritten(pair):
    primary, backup, log, proxy = pair
    primary.script = [(402, {"error": {"message": "Insufficient credits"}}, {})]
    assert make_role_ask(proxy, "coder", "primary-model")("s", "sys", "hi") == "hello"
    assert backup.seen[0]["body"]["model"] == "backup-model"
    assert backup.seen[0]["auth"] == f"Bearer {KEYS['BACKUP_KEY']}"
    switch = of(log, "provider_switched")
    assert switch == [{**switch[0], "role": "coder", "from": "gemma", "to": "groq"}]
    assert "402" in switch[0]["reason"]
    assert any("provider switch (coder): gemma → groq" in e["text"] for e in of(log, "decision"))
    post(proxy)  # the next request goes straight to the backup
    assert len(primary.seen) == 1 and len(backup.seen) == 2


def test_429_tokens_per_day_switches(pair):
    primary, backup, log, proxy = pair
    primary.script = [(429, {"error": {"message": "Limit reached on tokens per day (TPD)"}}, {})]
    assert post(proxy)[0] == 200
    assert len(primary.seen) == 1 and len(backup.seen) == 1
    assert of(log, "provider_switched")[0]["to"] == "groq"


def test_short_429_is_retried_on_same_provider(pair):
    primary, backup, log, proxy = pair
    primary.script = [(429, {"error": {"message": "slow down"}}, {"Retry-After": "0"})]
    assert post(proxy)[0] == 200
    assert len(primary.seen) == 2 and backup.seen == []
    assert of(log, "provider_switched") == []
    assert [e["status"] for e in of(log, "llm_usage")] == [429, 200]


def test_503_three_times_switches(pair):
    primary, backup, log, proxy = pair
    primary.script = [(503, {"error": "busy"}, {})] * 3
    assert post(proxy)[0] == 200
    assert len(primary.seen) == 3 and len(backup.seen) == 1
    assert "503" in of(log, "provider_switched")[0]["reason"]


def test_timeout_switches_without_retrying(pair):
    primary, backup, log, proxy = pair
    primary.delay = 2.0
    proxy.chains["coder"][0].timeout_s = 0.5
    assert post(proxy)[0] == 200
    assert len(primary.seen) == 1 and len(backup.seen) == 1
    assert "timed out" in of(log, "provider_switched")[0]["reason"]


def test_primary_comes_back_after_cooldown(pair):
    primary, backup, log, proxy = pair
    proxy.chains["coder"][0].cooldown_s = 0.2  # per provider (default 300 s) for 5xx/timeouts
    primary.script = [(503, {"error": "busy"}, {})] * 3
    post(proxy)
    time.sleep(0.3)
    post(proxy)
    assert len(primary.seen) == 4 and len(backup.seen) == 1
    back = of(log, "provider_switched")[-1]
    assert (back["from"], back["to"], back["reason"]) == ("groq", "gemma", "gemma available again")


def test_200_with_error_body_switches(pair):
    primary, backup, log, proxy = pair
    primary.script = [(200, {"error": {"code": 402, "message": "credits exhausted"}}, {})]
    status, body = post(proxy)
    assert status == 200 and body["choices"][0]["message"]["content"] == "hello"
    assert len(backup.seen) == 1


def test_all_exhausted_passes_last_response_through(pair):
    primary, backup, log, proxy = pair
    primary.script = [(402, {"error": {"message": "no credits"}}, {})]
    backup.script = [(429, {"error": {"message": "tokens per day"}}, {})]
    with pytest.raises(llm.RateLimited):
        make_role_ask(proxy, "coder", "primary-model")("s", "sys", "hi")
    assert any(e["text"] == "all providers exhausted (coder)" for e in of(log, "decision"))


def test_bad_key_on_fallback_disables_it_and_missing_key_is_skipped():
    primary, backup, third = Upstream(), Upstream(), Upstream()
    log = EventLog(None, echo=False)
    chain = [ModelRole(primary.base_url, "a", "PRIMARY_KEY", name="gemma"),
             ModelRole("http://127.0.0.1:1/v1", "x", "NOT_SET", name="openrouter"),
             ModelRole(backup.base_url, "b", "BACKUP_KEY", name="groq"),
             ModelRole(third.base_url, "c", "THIRD_KEY", name="ollama")]
    proxy = UsageProxy({"coder": chain}, log, key_lookup=KEYS.get)
    proxy.retry_delays = (0.01, 0.01)
    proxy.start()
    try:
        primary.script = [(402, {"error": "no credits"}, {})]
        backup.script = [(401, {"error": "invalid api key"}, {})]
        assert post(proxy)[0] == 200
        assert len(third.seen) == 1
        assert [(e["from"], e["to"]) for e in of(log, "provider_switched")][-1][1] == "ollama"
        texts = " ".join(e["text"] for e in of(log, "decision"))
        assert "NOT_SET" in texts and "401" in texts
        post(proxy)
        assert len(backup.seen) == 1 and len(third.seen) == 2  # groq stays disabled
    finally:
        proxy.stop()
        for upstream in (primary, backup, third):
            upstream.close()


def test_401_on_primary_passes_through(pair):
    primary, backup, log, proxy = pair
    primary.script = [(401, {"error": "invalid api key"}, {})]
    with pytest.raises(urllib.error.HTTPError) as error:
        post(proxy)
    assert error.value.code == 401 and backup.seen == []


def test_llm_usage_carries_provider_and_keys_never_logged(pair):
    primary, backup, log, proxy = pair
    primary.script = [(402, {"error": "no credits"}, {})]
    post(proxy)
    assert [(e["provider"], e["status"]) for e in of(log, "llm_usage")] == [("gemma", 402), ("groq", 200)]
    dumped = json.dumps(log.since(0))
    assert not any(key in dumped for key in KEYS.values())


def test_parallel_requests_during_a_switch_emit_one_switch(pair):
    primary, backup, log, proxy = pair
    primary.script = [(402, {"error": "no credits"}, {})] * 8
    results = []
    threads = [threading.Thread(target=lambda: results.append(post(proxy)[0])) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == [200] * 8
    assert len(of(log, "provider_switched")) == 1
    assert len(backup.seen) == 8


def test_single_provider_role_does_not_retry(pair):
    _, _, _, _ = pair
    upstream = Upstream([(503, {"error": "busy"}, {})])
    log = EventLog(None, echo=False)
    proxy = UsageProxy({"coder": ModelRole(upstream.base_url, "m", "PRIMARY_KEY")}, log, key_lookup=KEYS.get)
    proxy.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as error:
            post(proxy)
        assert error.value.code == 503 and len(upstream.seen) == 1
        assert of(log, "llm_usage")[0]["provider"] == "coder"
    finally:
        proxy.stop()
        upstream.close()


def test_upstream_uses_provider_timeout(pair, monkeypatch):
    _, _, _, proxy = pair
    import v2.usage_proxy as module
    seen = []
    real = module.urllib.request.urlopen

    def spy(request, *args, **kwargs):
        if "/coder/" not in request.full_url:  # the proxy's upstream call, not the test's own
            seen.append(kwargs.get("timeout"))
        return real(request, *args, **kwargs)

    monkeypatch.setattr(module.urllib.request, "urlopen", spy)
    proxy.chains["coder"][0].timeout_s = 77
    post(proxy)
    assert seen == [77]


def test_client_timeout_covers_the_chain(pair):
    _, _, _, proxy = pair
    assert proxy.roles["coder"].name == "gemma"  # roles keeps the primary (back-compat)
    assert proxy.client_timeout("coder") > 600 + 600


# -- metrics, report, event lines ---------------------------------------------------

def test_metrics_track_active_provider_switches_and_prices():
    s = Settings(models={"default": ModelRole("u", "m", "K", name="gemma")},
                 providers={"groq": ModelRole("u", "q", "K2", name="groq", price_in_per_m=1e6)})
    events = [{"i": 0, "t": 1.0, "type": "run_started", "run_id": "R"},
              {"i": 1, "t": 2.0, "type": "provider_switched", "role": "coder", "from": "gemma", "to": "groq",
               "reason": "HTTP 402"},
              {"i": 2, "t": 3.0, "type": "llm_usage", "role": "coder", "provider": "groq", "status": 200,
               "prompt_tokens": 2, "completion_tokens": 0}]
    m = metrics(events, s, 5.0)
    assert m["providers"]["coder"] == "groq" and m["providers"]["planner"] == "gemma"
    assert set(m["providers"]) == {"scout", "planner", "coder", "reviewer"}
    assert m["provider_switches"] == [{"role": "coder", "from": "gemma", "to": "groq", "reason": "HTTP 402", "t": 2.0}]
    assert m["cost_usd"] == pytest.approx(2.0)
    assert report_payload(m)["providers"]["coder"] == "groq"


def test_format_event_provider_switched():
    line = format_event({"type": "provider_switched", "role": "coder", "from": "gemma", "to": "groq",
                         "reason": "HTTP 402"})
    assert "coder" in line and "gemma → groq" in line and "HTTP 402" in line


def test_report_lists_switches_and_prices_by_provider(tmp_path):
    from tests.v2.fixtures import make_python_repo
    from v2.runctx2 import RunV2
    from v2.stations.deliver import build_report
    s = Settings(models={"default": ModelRole("u", "m", "K", name="gemma")},
                 providers={"groq": ModelRole("u", "q", "K2", name="groq", price_in_per_m=1e6)})
    run = RunV2.create(make_python_repo(tmp_path), s, {}, echo=False, run_id="F")
    run.log.emit("provider_switched", role="coder", **{"from": "gemma", "to": "groq"}, reason="HTTP 402: no credits")
    run.log.emit("llm_usage", role="coder", provider="groq", status=200, prompt_tokens=3, completion_tokens=0)
    report = build_report(run, "DONE", "p", "", [], None, 1)
    assert "## Model providers" in report and "- coder: gemma → groq (HTTP 402: no credits)" in report
    assert "Total estimated cost: 3.0000 USD" in report
    empty = RunV2.create(make_python_repo(tmp_path / "b"), s, {}, echo=False, run_id="G")
    assert "no provider switches" in build_report(empty, "DONE", "p", "", [], None, 1)


def test_backup_reasoning_is_stripped_by_the_proxy(pair):
    primary, backup, log, proxy = pair
    primary.script = [(402, {"error": "no credits"}, {})]
    long_reply = "<think>" + "x" * 400 + "</think>\nfinal answer"
    backup.script = [(200, {"choices": [{"message": {"content": long_reply}}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}, {})]
    _, body = post(proxy)
    assert body["choices"][0]["message"]["content"] == "final answer"
    usage = of(log, "llm_usage")[-1]
    assert usage["usage_estimated"] is True and usage["completion_tokens_est"] > 100  # recorded on the original


def test_reply_without_tags_is_byte_identical():
    raw = b'{"choices": [{"message": {"content": "  plain  "}}],   "usage": {}}'
    from v2.usage_proxy import _strip_reply
    assert _strip_reply({"model": "m"}, 200, raw) is raw
    assert _strip_reply({"stream": True}, 200, b'{"choices":[{"message":{"content":"<think>a</think>b"}}]}').startswith(b'{"choices":[{')


def test_switch_mark_down_durations():
    import math
    from v2.usage_proxy import COOLDOWN_S, MIN_DOWN_S, _down_seconds
    assert _down_seconds("You requested up to 4000 tokens, but can only afford 1200", None) == COOLDOWN_S
    assert _down_seconds("quota", 5) == MIN_DOWN_S
    assert _down_seconds("tokens per day", 20) == COOLDOWN_S
    assert _down_seconds("no credits", None) == math.inf
    assert _down_seconds("quota", 900) == 900


def test_role_price_override_wins_for_its_own_provider(tmp_path):
    path = tmp_path / "factory.toml"
    path.write_text('[providers.groq]\nbase_url = "u"\nmodel = "q"\nkey_env = "K"\nprice_in_per_m = 1.0\n'
                    '[models.coder]\nprovider = "groq"\nprice_in_per_m = 5.0\n', encoding="utf-8")
    s = load_settings(path)
    assert s.prices_for("coder", "groq").price_in_per_m == 5.0
    assert s.prices_for("planner", "groq").price_in_per_m == 1.0  # no role model: the provider's prices
    assert s.prices_for("planner") is None


def test_error_text_in_events_is_redacted():
    from v2.usage_proxy import _short
    text = _short(b'{"error": {"message": "see https://user:pw@example.com/x?key=SECRET for details"}}')
    assert "SECRET" not in text and "pw@" not in text and "https://example.com/x" in text


# -- adaptive timeout and per-provider cooldown (rehearsal: Gemma p95 93 s, hung requests ran 900 s) ------

def two_providers(timeout_a=900, timeout_b=900):
    """A coder chain of two providers (adaptive timeouts only apply to chains) and a single-provider scout."""
    log = EventLog(None, echo=False)
    gemma = ModelRole("http://x", "m", "PRIMARY_KEY", timeout_s=timeout_a, name="gemma")
    backup = ModelRole("http://y", "m", "BACKUP_KEY", timeout_s=timeout_b, name="backup")
    proxy = UsageProxy({"coder": [gemma, backup], "planner": [gemma, backup], "scout": [gemma]}, log,
                       key_lookup=KEYS.get)
    return proxy, gemma, backup, log


def test_effective_timeout_learns_from_successful_latencies():
    proxy, gemma, _, log = two_providers()
    for seconds in (49, 40, 55, 87, 60, 45, 70):
        proxy._learn_latency("coder", gemma, seconds)
    assert proxy.effective_timeout(gemma, "coder") == 900  # fewer than 8 samples: the configured timeout
    proxy._learn_latency("coder", gemma, 93)
    assert proxy.effective_timeout(gemma, "coder") == 186  # 2 × p95 (93 s) beats 1.5 × slowest (139.5 s)
    assert [e["text"] for e in of(log, "decision")] == ["timeout (coder/gemma) now 186 s (p95 93 s, slowest 93 s)"]
    for _ in range(30):  # a fast spell: never below 60 s; the window keeps the last 30
        proxy._learn_latency("coder", gemma, 5)
    assert proxy.effective_timeout(gemma, "coder") == 60
    for _ in range(30):  # a slow spell: never above timeout_s
        proxy._learn_latency("coder", gemma, 600)
    assert proxy.effective_timeout(gemma, "coder") == 900


def test_one_slow_outlier_widens_the_limit():
    proxy, gemma, _, _ = two_providers()
    for seconds in (30,) * 29 + (151,):  # p95 is 30 s, but one answer took 151 s
        proxy._learn_latency("coder", gemma, seconds)
    assert proxy.effective_timeout(gemma, "coder") == 151 * 1.5


def test_latencies_are_kept_per_role():
    proxy, gemma, _, _ = two_providers()
    for _ in range(10):
        proxy._learn_latency("planner", gemma, 10)  # short planner calls ...
    assert proxy.effective_timeout(gemma, "planner") == 60
    assert proxy.effective_timeout(gemma, "coder") == 900  # ... say nothing about the coder's long ones


def test_single_provider_roles_always_use_timeout_s():
    proxy, gemma, _, _ = two_providers()
    for _ in range(10):
        proxy._learn_latency("scout", gemma, 5)
    assert proxy.effective_timeout(gemma, "scout") == 900


def test_small_changes_are_not_announced():
    proxy, gemma, _, log = two_providers()
    for seconds in (90,) * 8 + (92, 95):  # 900 s → 180 s (logged), then 184 s, 190 s (within 20 %)
        proxy._learn_latency("coder", gemma, seconds)
    assert len(of(log, "decision")) == 1


def test_client_timeout_stays_above_the_sum_of_effective_timeouts():
    proxy, gemma, backup, _ = two_providers(200, 900)
    for _ in range(8):
        proxy._learn_latency("coder", backup, 50)
    assert proxy.effective_timeout(backup, "coder") == 100
    assert proxy.client_timeout("coder") >= (proxy.effective_timeout(gemma, "coder")
                                             + proxy.effective_timeout(backup, "coder"))
    assert proxy.client_timeout("scout") == 200


def test_client_timeout_covers_the_adaptive_retry_on_every_provider():
    """Worst case per provider with a learned limit: the cut try (limit) + the retry (timeout_s) + the retry budget."""
    from v2.usage_proxy import RETRY_BUDGET_S
    proxy, gemma, backup, _ = two_providers(200, 900)
    for _ in range(8):
        proxy._learn_latency("coder", gemma, 50)   # gemma's limit: 100 s
        proxy._learn_latency("coder", backup, 40)  # backup's limit: 80 s
    worst = (100 + 200) + (80 + 900) + RETRY_BUDGET_S * 2
    assert proxy.effective_timeout(gemma, "coder") == 100 and proxy.effective_timeout(backup, "coder") == 80
    assert proxy.client_timeout("coder") >= worst
    fresh, *_ = two_providers(200, 900)  # nothing learned yet: just the timeouts
    assert fresh.client_timeout("coder") == 200 + 900 + RETRY_BUDGET_S * 2


def test_early_short_calls_do_not_cut_a_slow_healthy_call(pair, monkeypatch):
    """Short calls teach a tight limit; a slower (healthy) answer is cut by it, retried once with the
    full timeout_s, succeeds, and teaches the limit. No failover, no provider marked down."""
    import v2.usage_proxy as module
    primary, backup, log, proxy = pair
    monkeypatch.setattr(module, "MIN_TIMEOUT_S", 0.1)  # seconds instead of minutes
    gemma = proxy.chains["coder"][0]
    gemma.timeout_s = 5
    for _ in range(8):
        proxy._learn_latency("coder", gemma, 0.05)
    assert proxy.effective_timeout(gemma, "coder") == 0.1
    primary.delay = 0.5  # the "100 s coder call"
    assert post(proxy)[0] == 200
    assert len(primary.seen) == 2 and backup.seen == [] and of(log, "provider_switched") == []
    assert "adaptive timeout too tight (coder/gemma) → retrying with 5 s" in [e["text"] for e in of(log, "decision")]
    assert proxy.effective_timeout(gemma, "coder") >= 0.5 * 1.5  # the slow answer widened the limit
    assert "gemma" not in proxy._down


def test_upstream_call_uses_the_learned_timeout(pair, monkeypatch):
    _, _, _, proxy = pair
    import v2.usage_proxy as module
    seen = []
    real = module.urllib.request.urlopen

    def spy(request, *args, **kwargs):
        if "/coder/" not in request.full_url:
            seen.append(kwargs.get("timeout"))
        return real(request, *args, **kwargs)

    monkeypatch.setattr(module.urllib.request, "urlopen", spy)
    for _ in range(9):
        post(proxy)  # quick successes (well under a second each)
    assert seen[:8] == [600] * 8 and seen[8] == 60  # clamp(max(2 × p95, 1.5 × slowest), 60, 600)


def test_hung_provider_cooldown_is_per_provider_and_defaults_to_300():
    assert ModelRole("u", "m", "K").cooldown_s == 300


def test_cooldown_s_is_read_from_the_config(tmp_path):
    path = tmp_path / "f.toml"
    path.write_text('[providers.gemma]\nbase_url = "u"\nmodel = "m"\nkey_env = "K"\ncooldown_s = 120\n'
                    '[models.default]\nprovider = "gemma"\n', encoding="utf-8")
    assert load_settings(path).role("coder").cooldown_s == 120


def test_503s_keep_the_provider_out_for_its_cooldown(pair):
    primary, backup, log, proxy = pair
    proxy.chains["coder"][0].cooldown_s = 120
    primary.script = [(503, {"error": "busy"}, {})] * 3
    post(proxy)
    until, _ = proxy._down["gemma"]
    assert 100 < until - time.monotonic() <= 120

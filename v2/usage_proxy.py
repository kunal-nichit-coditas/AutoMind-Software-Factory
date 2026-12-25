"""A local HTTP proxy between the agents (Aider, our asks) and the model providers.

Clients talk to http://127.0.0.1:<port>/<role>/v1/...; the proxy swaps in the real API key,
forwards to the role's provider, passes the answer back, and records token usage.

Provider failover: a role may have a chain of providers (primary first, then backups). When a
provider runs out of quota or credits, or keeps failing, the proxy marks it unavailable and replays
the same request on the next provider; the client only sees a slower success. A chain of one
behaves exactly like a plain proxy (no proxy-side retries, every answer passed through).
"""
import dataclasses
import http.client
import json
import math
import re
import threading
import time
import urllib.error
from collections import deque
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable

import config
from events import EventLog
from v2.reasoning import has_reasoning, strip_reasoning
from v2.reporter import redact
from v2.settings import DEFAULT_TIMEOUT_S, ModelRole

USER_AGENT = "AutoMind-Factory/2"  # urllib's default is rejected by some providers
RETRY_STATUSES = (408, 500, 502, 503, 504)
HARD_WORDS = ("per day", "per-day", "perday", "credits", "insufficient")  # will not clear soon
LONG_RESET_S = 300  # a rate limit that resets later than this counts as exhausted
MAX_RETRY_AFTER_S = 30  # longer waits are not worth it: switch instead
RETRY_BUDGET_S = 45  # most time one provider may spend on one request (calls + waits) before we switch
COOLDOWN_S = 600  # quota-type exhaustion (credits, a daily limit) keeps a provider out at least this long
# (a provider that kept failing with 5xx/timeouts comes back after its own `cooldown_s`, default 300 s)
MIN_DOWN_S = 60  # a switched-away provider stays out at least this long, even with a shorter reset
# Adaptive timeout: a hung request should not cost the full configured timeout once we know how fast a
# provider usually answers. Rehearsal (Gemma): p50 49 s, p95 93 s, max 151 s; hung requests never answered.
LATENCY_SAMPLES = 30  # successful completions remembered per (role, provider)
MIN_SAMPLES = 8  # before this many, the configured timeout_s is used
TIMEOUT_FACTOR = 2  # effective timeout = clamp(max(2 × p95, 1.5 × slowest), MIN_TIMEOUT_S, timeout_s)
MAX_FACTOR = 1.5
MIN_TIMEOUT_S = 60
# A request cut by the adaptive limit is retried once with the full timeout_s before it counts as a failure,
# so a learned limit can never take a healthy provider out of rotation. Single-provider roles always use timeout_s.
ANNOUNCE_CHANGE = 0.2  # a change of the effective timeout by more than 20 % is logged as a decision
CAP_FIELDS = ("max_tokens", "max_completion_tokens")  # the two names of the output cap in a completion request
# A provider that cannot take our output cap answers one of these statuses with one of these words in the error.
CAP_REFUSED_STATUSES = (400, 413, 422)
CAP_REFUSED_WORDS = (*CAP_FIELDS, "context length", "context_length", "request too large")


def classify(status: int, headers, body_text: str) -> str:
    """What to do with an upstream answer: "ok" | "retry" (same provider) | "switch" (next provider) | "fail".

    "fail" means pass the answer to the client unchanged (e.g. 400 bad request).
    """
    error = _body_error(body_text)
    if status == 200 and error is not None:  # OpenRouter reports some failures inside a 200 body
        code = error.get("code")
        status = int(code) if str(code).isdigit() else 503
    if 200 <= status < 400:
        return "ok"
    if status == 402:
        return "switch"
    if status == 429:
        return _classify_429(headers, body_text)
    if status in RETRY_STATUSES:
        return "retry"
    return "fail"


def _classify_429(headers, body_text: str) -> str:
    """A rate limit: "switch" when it will not clear soon, else "retry".

    Hard words (a daily limit, credits) always switch. Soft signals (any "quota", Gemini's
    RESOURCE_EXHAUSTED + QuotaFailure) also cover per-minute limits, so they retry when the reset is
    known and short. Otherwise only a far-away reset switches.
    """
    text = body_text.lower()
    if any(word in text for word in HARD_WORDS):
        return "switch"
    reset = reset_seconds(headers, body_text)
    if "quota" in text or ("resource_exhausted" in text and "quotafailure" in text):
        return "retry" if reset is not None and reset <= MAX_RETRY_AFTER_S else "switch"
    return "switch" if reset is not None and reset > LONG_RESET_S else "retry"


def reset_seconds(headers, body_text: str = "") -> float | None:
    """Seconds until the limit that was hit resets.

    In order: retry-after, Gemini's retryDelay, then x-ratelimit-reset* (the one matching the limit
    named in the body, e.g. tokens, else the soonest). Unrelated limits are never combined: Groq
    always sends a minutes-long reset-requests even when only the tokens-per-minute limit was hit.
    """
    lowered = _lower(headers)
    retry_after = _duration(lowered.get("retry-after", ""))
    if retry_after is not None:
        return retry_after
    delay = re.search(r'"retryDelay"\s*:\s*"([\d.]+)s"', body_text or "")
    if delay:
        return float(delay.group(1))
    resets = {name: _duration(value) for name, value in lowered.items() if name.startswith("x-ratelimit-reset")}
    resets = {name: seconds for name, seconds in resets.items() if seconds is not None}
    if not resets:
        return None
    text = (body_text or "").lower()
    for kind in ("tokens", "requests"):
        if f"x-ratelimit-reset-{kind}" in resets and kind in text:
            return resets[f"x-ratelimit-reset-{kind}"]
    return min(resets.values())


def _down_seconds(text: str, reset: float | None) -> float:
    """How long a provider we switched away from (quota/credits) stays out of rotation."""
    lower = text.lower()
    if "afford" in lower:  # OpenRouter: this request's max_tokens is too big for the balance; others may fit
        return COOLDOWN_S
    if reset is None:
        return math.inf  # unknown: for the rest of the run
    floor = COOLDOWN_S if any(word in lower for word in HARD_WORDS) else MIN_DOWN_S
    return max(reset, floor)


def _duration(value: str) -> float | None:
    """'12', '7.66s', '2m59.5s', '1h2m' or an epoch time (s or ms) -> seconds from now; None if unreadable."""
    value = str(value).strip()
    if not value:
        return None
    try:
        number = float(value)
    except ValueError:
        parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?(?:([\d.]+)ms)?", value)
        if not parts or not any(parts.groups()):
            return None
        h, m, s, ms = (float(g) if g else 0.0 for g in parts.groups())
        return h * 3600 + m * 60 + s + ms / 1000
    if number > 1e12:  # epoch milliseconds (OpenRouter)
        return number / 1000 - time.time()
    if number > 1e9:  # epoch seconds
        return number - time.time()
    return number


def _lower(headers) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers.items() if headers else [])}


def _body_error(body_text: str) -> dict | None:
    """The `error` object of a JSON body that has no answer in it, or None."""
    parsed = _parse_json(body_text.encode() if isinstance(body_text, str) else body_text)
    if isinstance(parsed, list) and parsed:  # Gemini sometimes wraps the error in a list
        parsed = parsed[0]
    if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) and "choices" not in parsed:
        return parsed["error"]
    return None


class UsageProxy:
    def __init__(self, roles: dict[str, ModelRole | list[ModelRole]], log: EventLog,
                 key_lookup: Callable[[str], str | None] = config.get_env):
        self.chains = {role: _as_chain(role, value) for role, value in roles.items()}
        self.roles = {role: chain[0] for role, chain in self.chains.items()}  # the primaries (back-compat)
        self.log = log
        self.key_lookup = key_lookup
        self.retry_delays = (2, 5)  # backoff before the 1st and 2nd proxy-side retry
        self._lock = threading.Lock()
        self._down: dict[str, tuple[float, str]] = {}  # provider name -> (unavailable until, reason)
        self._active = {role: chain[0].name for role, chain in self.chains.items()}
        self._order = dict(self.chains)  # role -> providers in the order to try; use_backup() rotates it
        self._all_down_said: set[str] = set()
        self._cap_refused_said: set[tuple[str, str]] = set()  # (role, provider) that refused our output cap
        self._latencies: dict[tuple[str, str], deque] = {}  # (role, provider) -> recent successful seconds
        self._announced: dict[tuple[str, str], float] = {}  # (role, provider) -> the effective timeout last logged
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

    def use_backup(self, role: str) -> str | None:
        """Send the role's next requests to the next available provider after its active one; returns its name.

        For a caller whose reply was useless although the provider is up (e.g. cut off at the output cap).
        The skipped provider stays available: last in line for this role, unchanged for the others. The new
        order lasts until the next use_backup(). None, and no change, when no other provider is usable.
        """
        usable = {p.name for p in self.chains.get(role, []) if self.key_lookup(p.key_env)}
        with self._lock:
            order = self._order.get(role, [])
            names = [p.name for p in order]
            previous = self._active.get(role)
            at = names.index(previous) if previous in names else 0
            now = time.monotonic()
            name = next((n for n in names[at + 1:] + names[:at]
                         if n in usable and self._down.get(n, (0.0, ""))[0] <= now), None)
            if name is None:
                return None
            self._order[role] = order[at + 1:] + order[:at + 1]
            self._active[role] = name
        self._say_switch(role, previous, name, f"backup requested instead of {previous}")
        return name

    def client_timeout(self, role: str) -> float:
        """How long a client should wait for one request: every provider in the chain may be tried.

        Covers the worst case, so a client (Aider) never gives up before the proxy does: per provider
        the learned limit plus the retry with the full timeout_s (or just timeout_s while nothing is
        learned), plus the retry budget.
        """
        chain = self.chains.get(role) or []
        if not chain:
            return DEFAULT_TIMEOUT_S
        if len(chain) == 1:
            return chain[0].timeout_s  # single-provider roles: no adaptive limit, no proxy retries
        return sum(self._worst_case_s(p, role) for p in chain) + RETRY_BUDGET_S * len(chain)

    def _worst_case_s(self, provider: ModelRole, role: str) -> float:
        """The longest one request can wait on `provider`: a cut adaptive try plus the full-timeout retry."""
        limit = self.effective_timeout(provider, role)
        return limit + provider.timeout_s if limit < provider.timeout_s else provider.timeout_s

    def effective_timeout(self, provider: ModelRole, role: str) -> float:
        """The upstream timeout for one of `role`'s requests to `provider`.

        timeout_s for single-provider roles and until MIN_SAMPLES successes are known; then
        max(2 × p95, 1.5 × the slowest recent success), kept between MIN_TIMEOUT_S and timeout_s.
        """
        if len(self.chains.get(role) or []) <= 1:
            return provider.timeout_s
        with self._lock:
            samples = sorted(self._latencies.get((role, provider.name), ()))
        if len(samples) < MIN_SAMPLES:
            return provider.timeout_s
        learned = max(TIMEOUT_FACTOR * _p95(samples), MAX_FACTOR * samples[-1])
        return min(provider.timeout_s, max(MIN_TIMEOUT_S, learned))

    def _learn_latency(self, role: str, provider: ModelRole, seconds: float) -> None:
        """Remember one successful completion's latency; log when the effective timeout moves by > 20 %."""
        key = (role, provider.name)
        with self._lock:
            self._latencies.setdefault(key, deque(maxlen=LATENCY_SAMPLES)).append(seconds)
            samples = sorted(self._latencies[key])
        new = self.effective_timeout(provider, role)
        with self._lock:
            old = self._announced.get(key, float(provider.timeout_s))
            changed = abs(new - old) > ANNOUNCE_CHANGE * old
            if changed:
                self._announced[key] = new
        if changed:
            self.log.emit("decision", text=f"timeout ({role}/{provider.name}) now {new:.0f} s "
                                           f"(p95 {_p95(samples):.0f} s, slowest {samples[-1]:.0f} s)")

    def _call_adaptive(self, role: str, provider: ModelRole, key: str, request: dict):
        """One upstream call under the adaptive limit. A timeout under a limit tighter than timeout_s is
        retried once with the full timeout_s; a success (either way) teaches the limit its latency."""
        limit = self.effective_timeout(provider, role)
        cap = provider.output_cap(role)
        started = time.monotonic()
        result = self._call(provider, key, request, limit, cap)
        if _cap_refused(result[0], result[1]) and _request_body(request, provider, cap) != _request_body(request, provider):
            with self._lock:
                say = (role, provider.name) not in self._cap_refused_said
                self._cap_refused_said.add((role, provider.name))
            if say:
                self.log.emit("decision", text=f"output cap {cap} refused ({role}/{provider.name}) → sending without it; "
                                               f"set max_tokens for this provider: {_short(result[1])}")
            cap = 0
            started = time.monotonic()
            result = self._call(provider, key, request, limit, cap)
        if result[0] is None and _timed_out(result[4]) and limit < provider.timeout_s:
            self.log.emit("decision", text=f"adaptive timeout too tight ({role}/{provider.name}) → "
                                           f"retrying with {provider.timeout_s} s")
            started = time.monotonic()
            result = self._call(provider, key, request, provider.timeout_s, cap)
        if result[0] == 200 and request["counts_usage"]:
            self._learn_latency(role, provider, time.monotonic() - started)
        return result

    # -- request handling ---------------------------------------------------

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        parts = handler.path.split("/", 3)  # ["", role, "v1", rest]
        role = parts[1] if len(parts) > 1 else ""
        chain = self.chains.get(role)
        if chain is None or len(parts) < 4 or parts[2] != "v1":
            return self._reply(handler, 404, {"error": f"unknown role or path: {handler.path}"})
        counts_usage = "completions" in parts[3].split("?")[0]  # ignore e.g. GET /models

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
        request = {"method": handler.command, "path": parts[3], "body": body, "json": _parse_json(body),
                   "content_type": handler.headers.get("Content-Type"), "counts_usage": counts_usage}

        if len(chain) == 1:  # a single provider: forward once, pass everything through
            status, data, content_type, _ = self._attempt(role, chain[0], request, retries=False)
            return self._send(handler, status, data, content_type)

        last = None
        tried: set[str] = set()
        while (provider := self._pick(role, tried)) is not None:
            tried.add(provider.name)
            status, data, content_type, verdict = self._attempt(role, provider, request, retries=counts_usage)
            last = (status, data, content_type)
            if verdict in ("ok", "fail") or not counts_usage:
                with self._lock:
                    self._all_down_said.discard(role)
                return self._send(handler, status, data, content_type)
        with self._lock:
            say = role not in self._all_down_said
            self._all_down_said.add(role)
        if say:
            self.log.emit("decision", text=f"all providers exhausted ({role})")
        if last is None:  # everything was already marked unavailable: give the primary one more try
            last = self._attempt(role, chain[0], request, retries=False)[:3]
        return self._send(handler, *last)

    def _pick(self, role: str, tried: set[str]) -> ModelRole | None:
        """The first available provider in the role's order not yet tried; announces a change of provider."""
        primary, order = self.chains[role][0], self._order[role]
        for provider in order:
            if provider.name in tried:
                continue
            if provider is not primary and not self.key_lookup(provider.key_env):
                self._mark_down(provider, math.inf, f"key {provider.key_env} not set", skipped=True)
                continue
            with self._lock:
                if self._order[role] is not order:  # use_backup() was called meanwhile: start over with its order
                    break
                now = time.monotonic()
                if self._down.get(provider.name, (0.0, ""))[0] > now:
                    continue
                previous = self._active[role]
                self._active[role] = provider.name
                down_until, why = self._down.get(previous, (0.0, ""))
                reason = why if down_until > now else f"{provider.name} available again"
            if previous != provider.name:
                self._say_switch(role, previous, provider.name, reason)
            return provider
        else:
            return None
        return self._pick(role, tried)

    def _say_switch(self, role: str, previous: str, name: str, reason: str) -> None:
        self.log.emit("decision", text=f"provider switch ({role}): {previous} → {name} — {reason}")
        self.log.emit("provider_switched", role=role, **{"from": previous, "to": name}, reason=reason)

    def _mark_down(self, provider: ModelRole, seconds: float, reason: str, skipped: bool = False) -> None:
        """Take a provider out of rotation for `seconds` (math.inf: for the rest of the run)."""
        with self._lock:
            already = self._down.get(provider.name, (0.0, ""))[0] > time.monotonic()
            self._down[provider.name] = (time.monotonic() + seconds, reason)
        if skipped and not already:
            self.log.emit("decision", text=f"provider skipped: {provider.name} — {reason}")

    def _attempt(self, role: str, provider: ModelRole, request: dict, retries: bool):
        """Send the request to one provider, retrying short failures; returns (status, data, content_type, verdict).

        A "switch" verdict has already taken the provider out of rotation.
        """
        key = self.key_lookup(provider.key_env)
        if not key:
            self._record_failure(request, role, provider, 500, 0.0)
            data = json.dumps({"error": f"missing API key: set {provider.key_env}"}).encode()
            if retries:
                self._mark_down(provider, math.inf, f"key {provider.key_env} not set", skipped=True)
            return 500, data, "application/json", "switch"

        started = time.monotonic()
        for attempt in range(len(self.retry_delays) + 1):
            status, data, content_type, headers, error = self._call_adaptive(role, provider, key, request)
            seconds = round(time.monotonic() - started, 2)
            if status is None:  # never got an answer: connection refused, timed out, ...
                self._record_failure(request, role, provider, 502, seconds)
                status, content_type = 502, "application/json"
                data = json.dumps({"error": f"upstream unreachable: {error}"}).encode()
                verdict, text = "retry", ""
                timed_out = _timed_out(error)
            else:
                if request["counts_usage"]:
                    self._record(role, provider, request["json"], data, status, seconds)  # the original reply
                    data = _strip_reply(request["json"], status, data)
                text = data.decode("utf-8", errors="replace")
                verdict, timed_out = classify(status, headers, text), False
            if not retries:
                return status, data, content_type, verdict
            if status in (401, 403) and provider is not self.chains[role][0]:
                self._mark_down(provider, math.inf, f"HTTP {status} (bad key?): {provider.name} disabled for this run")
                return status, data, content_type, "switch"
            if verdict in ("ok", "fail"):
                return status, data, content_type, verdict
            reset = reset_seconds(headers, text)
            if verdict == "switch":  # out of quota or credits: back only after the reset, if we know it
                self._mark_down(provider, _down_seconds(text, reset), f"HTTP {status}: {_short(data)}")
                return status, data, content_type, "switch"
            # retry-class: wait and try the same provider again while the time budget allows
            delay = self.retry_delays[attempt] if attempt < len(self.retry_delays) else None
            if delay is not None and reset is not None and reset <= MAX_RETRY_AFTER_S:
                delay = max(0.0, reset)  # honour a short retry-after
            too_long = reset is not None and reset > MAX_RETRY_AFTER_S
            if delay is None or too_long or timed_out or time.monotonic() - started + delay > RETRY_BUDGET_S:
                why = "timed out" if timed_out else f"HTTP {status}"
                self._mark_down(provider, max(reset, MIN_DOWN_S) if too_long else provider.cooldown_s,
                                f"{why} after {attempt + 1} tries: {_short(data)}")
                return status, data, content_type, "switch"
            time.sleep(delay)
        raise AssertionError("unreachable: the last try always returns")

    def _call(self, provider: ModelRole, key: str, request: dict, timeout: float, cap: int = 0):
        """One upstream HTTP call: (status, data, content_type, headers, None) or (None, ..., error)."""
        body = _request_body(request, provider, cap)
        headers = {"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT}
        if request["content_type"]:
            headers["Content-Type"] = request["content_type"]
        url = f"{provider.base_url.rstrip('/')}/{request['path']}"
        upstream = urllib.request.Request(url, data=body or None, headers=headers, method=request["method"])
        try:
            try:
                with urllib.request.urlopen(upstream, timeout=timeout) as response:
                    return response.status, response.read(), response.headers.get("Content-Type"), response.headers, None
            except urllib.error.HTTPError as error:
                return error.code, error.read(), error.headers.get("Content-Type"), error.headers, None
        except (OSError, http.client.HTTPException) as error:
            return None, b"", None, {}, error

    def _record_failure(self, request: dict, role: str, provider: ModelRole, status: int, seconds: float) -> None:
        """A call that never got an upstream answer: still visible as an llm_usage event."""
        if not request["counts_usage"]:
            return
        payload = request["json"]
        model = payload.get("model") if isinstance(payload, dict) else None
        self.log.emit("llm_usage", role=role, provider=provider.name, model=model, status=status,
                      seconds=seconds, prompt_tokens=None, completion_tokens=None)

    def _record(self, role: str, provider: ModelRole, request_json, data: bytes, status: int, seconds: float) -> None:
        """Emit one llm_usage event; tokens are None when unknown (errors, streaming)."""
        response_json = _parse_json(data)
        usage = response_json.get("usage") if isinstance(response_json, dict) else None
        streaming = isinstance(request_json, dict) and request_json.get("stream") is True
        counted = status == 200 and not streaming and isinstance(usage, dict)
        model = response_json.get("model") if isinstance(response_json, dict) else None
        if not model and isinstance(request_json, dict):
            model = request_json.get("model")
        extra = {}
        finish_reason = _finish_reason(response_json) if status == 200 else None
        if finish_reason:
            extra["finish_reason"] = finish_reason
        if finish_reason == "length":
            extra["truncated"] = True
        if counted:  # some open-weight endpoints report ~1 completion token for long replies: estimate instead
            content = _reply_content(response_json)
            completion = usage.get("completion_tokens")
            if isinstance(completion, int) and completion < 5 and len(content) > 200:
                extra.update(completion_tokens_est=len(content) // 4, usage_estimated=True)
        self.log.emit(
            "llm_usage", role=role, provider=provider.name, model=model, status=status, seconds=seconds,
            prompt_tokens=usage.get("prompt_tokens") if counted else None,
            completion_tokens=usage.get("completion_tokens") if counted else None,
            **extra,
        )
        if finish_reason == "length":
            tokens = (usage.get("completion_tokens") if counted else None) or "unknown"
            self.log.emit("decision", text=f"reply cut off at the output limit ({role}/{provider.name}): "
                                           f"{tokens} output tokens in {seconds:.0f} s")

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, status: int, data: bytes, content_type: str | None) -> None:
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", content_type or "application/json")
            handler.send_header("Content-Length", str(len(data)))
            handler.end_headers()
            handler.wfile.write(data)
        except OSError:  # the client hung up (e.g. its own timeout); nothing left to do
            pass

    @classmethod
    def _reply(cls, handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
        cls._send(handler, status, json.dumps(payload).encode(), "application/json")


def _request_body(request: dict, provider: ModelRole, cap: int = 0) -> bytes:
    """The body to send: the provider's own model name, and at most `cap` output tokens (0: as the client asked).

    Untouched bytes when nothing changes; only JSON completion requests get a cap.
    """
    payload = request["json"]
    if not isinstance(payload, dict):
        return request["body"]
    changes = {}
    if payload.get("model") not in (None, provider.model):
        changes["model"] = provider.model
    if cap and request["counts_usage"]:
        asked = {name: payload[name] for name in CAP_FIELDS if payload.get(name) is not None} or {"max_tokens": math.inf}
        changes.update({name: cap for name, value in asked.items()
                        if isinstance(value, (int, float)) and value > cap})
    return json.dumps({**payload, **changes}).encode() if changes else request["body"]


def _cap_refused(status: int | None, data: bytes) -> bool:
    return status in CAP_REFUSED_STATUSES and any(word.encode() in data.lower() for word in CAP_REFUSED_WORDS)


def _timed_out(error) -> bool:
    return isinstance(error, TimeoutError) or "timed out" in str(error)


def _p95(sorted_samples: list[float]) -> float:
    """The 95th percentile (nearest rank) of an already sorted, non-empty list."""
    return sorted_samples[max(math.ceil(0.95 * len(sorted_samples)) - 1, 0)]


def _as_chain(role: str, value) -> list[ModelRole]:
    """A role's providers as a non-empty list; unnamed ones are named after the role."""
    chain = list(value) if isinstance(value, (list, tuple)) else [value]
    if not chain:
        raise ValueError(f"role '{role}' has no provider")
    return [p if p.name else dataclasses.replace(p, name=role) for p in chain]


def _strip_reply(request_json, status: int, data: bytes) -> bytes:
    """A 200 non-streaming reply with inline reasoning removed from each choice; untouched bytes otherwise."""
    if status != 200 or (isinstance(request_json, dict) and request_json.get("stream") is True):
        return data
    reply = _parse_json(data)
    if not isinstance(reply, dict) or not isinstance(reply.get("choices"), list):
        return data
    changed = False
    for choice in reply["choices"]:
        message = choice.get("message") if isinstance(choice, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and has_reasoning(content):
            message["content"] = strip_reasoning(content)
            changed = True
    return json.dumps(reply).encode() if changed else data


def _short(data: bytes) -> str:
    """The provider's error message, cut short and with URLs redacted, for an event line."""
    error = _body_error(data.decode("utf-8", errors="replace"))
    text = str(error.get("message", "")) if error else data.decode("utf-8", errors="replace")
    return redact(" ".join(text.split()))[:160] or "no details"


def _reply_content(response_json) -> str:
    """The first choice's text, or "" when the response has no such field."""
    try:
        return response_json["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return ""


def _finish_reason(response_json) -> str | None:
    """Why the first choice ended ("stop", "length", ...), or None when the response does not say."""
    try:
        return response_json["choices"][0]["finish_reason"]
    except (KeyError, IndexError, TypeError):
        return None


def _parse_json(raw: bytes):
    try:
        return json.loads(raw)
    except ValueError:
        return None

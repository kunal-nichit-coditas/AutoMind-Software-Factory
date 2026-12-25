"""The Setup & Start page's logic (no HTTP here): read and write factory.toml and .env, test the model, queue a run.

The page lets a team configure the model endpoint, key and reporting and start a run without editing files.
Everything the page sends is untrusted: it is validated here, keys are written to `.env` only, and neither a
key nor the report's auth header is ever sent back to the page.
"""
from __future__ import annotations

import dataclasses
import json
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import config
from events import EventLog
from v2.llm_roles import make_role_ask
from v2.reporter import parse_auth_header, redact
from v2.settings import ModelRole, Settings, load_settings
from v2.usage_proxy import UsageProxy

KEY_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
DEFAULT_KEY_ENV = "OPENWEIGHT_API_KEY"
DEFAULT_TIMEOUT_S = 200
TIMEOUT_RANGE = (30, 3600)
REASONING_TAGS = ("", "think", "thought")
EDIT_FORMATS = ("whole", "diff")
MAX_KEY_CHARS = 4096
MAX_TEXT_CHARS = 500  # a URL, a model name, a team name
MAX_PROBLEM_CHARS = 60_000
TEST_CAP_S = 120  # the connection test gives up after this
TEST_PROMPT = "Reply with exactly: OK"
TEST_REPLY_CHARS = 40
PRIMARY, BACKUP = "primary", "backup"  # the [providers.*] names the page manages
# [models.default] fields that the page's provider replaces (inline values would override the provider's).
PROVIDER_FIELDS = ("base_url", "model", "key_env", "timeout_s", "reasoning_tag", "edit_format")
# Provider fields the page does not edit: moved from an inline [models.default] (or its old provider) to primary.
CARRIED_FIELDS = ("price_in_per_m", "price_out_per_m", "cooldown_s", "max_tokens")


class Invalid(ValueError):
    """A value the page sent that cannot be saved; the message is shown on the page."""


@dataclass
class StartRequest:
    """A run the page asked for, handed to the main thread."""
    repo: str
    fork: bool
    problem: str
    auto: bool
    problem_file: Path


class SetupService:
    """State and actions behind `/api/setup/*`. Paths are injectable so tests never touch the real files."""

    def __init__(self, config_path: Path, env_path: Path | None = None, inputs_dir: Path | None = None,
                 example_path: Path | None = None):
        self.config_path = Path(config_path)
        self.env_path = Path(env_path) if env_path else config.ROOT / ".env"
        self.inputs_dir = Path(inputs_dir) if inputs_dir else config.ROOT / "runs-input"
        self.example_path = Path(example_path) if example_path else config.ROOT / "factory.example.toml"
        self._starts: queue.Queue[StartRequest] = queue.Queue()
        self._lock = threading.Lock()
        self._busy = False  # a start was accepted and its run has not ended yet
        self._status = {"phase": "idle", "error": "", "status": ""}

    # ------------------------------------------------------------ reading

    def key_present(self, name: str) -> bool:
        return bool(name) and self._key(name) is not None

    def env_error(self) -> str:
        """Why .env cannot be read (e.g. saved as UTF-16 by PowerShell 5.1), or "" when it is fine."""
        try:
            config.read_env_file(self.env_path)
        except config.EnvFileError as error:
            return str(error)
        return ""

    def view(self, run_active: bool) -> dict:
        """What the page shows: the settings it manages, without any key value or auth header value."""
        error = ""
        try:
            settings = load_settings(self.config_path)
        except (OSError, ValueError) as problem:  # tomllib.TOMLDecodeError is a ValueError
            settings, error = Settings(), f"{self.config_path.name} could not be read: {problem}"
        try:
            primary = settings.role("default")
        except KeyError:
            primary = ModelRole(base_url="", model="", key_env=DEFAULT_KEY_ENV, edit_format="whole",
                                timeout_s=DEFAULT_TIMEOUT_S)
        backups = [settings.providers[name] for name in settings.fallbacks.get("default", [])
                   if name in settings.providers]
        report = settings.report
        view = {
            "providers": [self._provider_view(primary)],
            "fallbacks": [self._provider_view(p) for p in backups],
            "report": {"url": report.url, "team": report.team, "auth_header_set": bool(report.auth_header),
                       "token_set": self.key_present("FACTORY_TOKEN"),
                       "interval_s": report.interval_s},
            "config_path": str(self.config_path),
            "config_exists": self.config_path.is_file(),
            "run_active": run_active or self.busy,
            "start": self.status(),
        }
        problems = [p for p in (error, self.env_error()) if p]
        if problems:
            view["config_error"] = " ".join(problems)
        view["overrides"] = sorted(role for role in settings.models if role != "default")
        return view

    def _provider_view(self, provider: ModelRole) -> dict:
        return {"name": provider.name, "base_url": provider.base_url, "model": provider.model,
                "key_env": provider.key_env, "key_present": self.key_present(provider.key_env),
                "timeout_s": provider.timeout_s, "reasoning_tag": provider.reasoning_tag,
                "edit_format": provider.edit_format}

    # ------------------------------------------------------------ saving settings

    def save(self, body: dict) -> tuple[int, dict]:
        """Validate the page's settings and write factory.toml (keeping everything the page does not manage)."""
        try:
            primary = _provider_fields(body.get("primary"), "primary")
            backup = body.get("backup")
            backup = _provider_fields(backup, "backup") if backup else None
            report = _report_fields(body.get("report"))
        except Invalid as error:
            return 400, {"error": str(error)}
        try:
            data = self._current_data()
        except (OSError, ValueError) as error:
            return 400, {"error": f"{self.config_path.name} could not be read, fix or delete it first: {error}"}
        _apply(data, primary, backup, report)
        try:
            text = dumps_toml(data)
            load_settings_text(text)  # never write a file the factory cannot load
        except ValueError as error:
            return 400, {"error": f"the settings could not be written: {error}"}
        if self.config_path.is_file():
            original = self.config_path.with_name(self.config_path.name + ".orig")
            if not original.exists():  # the hand-written file, kept once (comments included)
                shutil.copyfile(self.config_path, original)
            shutil.copyfile(self.config_path, self.config_path.with_name(self.config_path.name + ".bak"))
        _atomic_write(self.config_path, text)
        return 200, {"saved": True, "config_path": str(self.config_path)}

    def _current_data(self) -> dict:
        """factory.toml as a dict; without one, the example's settings (limits, timeouts, ...) as a start."""
        for path in (self.config_path, self.example_path):
            if path.is_file():
                return tomllib.loads(path.read_text(encoding="utf-8"))
        return {}

    # ------------------------------------------------------------ saving a key

    def save_key(self, body: dict) -> tuple[int, dict]:
        """Write `NAME=value` into .env (replacing that name's line, any case). The value is never echoed."""
        name, value = body.get("key_env"), body.get("value")
        if not isinstance(name, str) or not KEY_NAME.match(name):
            return 400, {"error": "the key variable name must be letters, digits or _ (not starting with a digit)"}
        if not isinstance(value, str) or not value.strip():
            return 400, {"error": "please paste the key"}
        value = value.strip()
        if len(value) > MAX_KEY_CHARS or not _one_line(value):
            return 400, {"error": f"the key must be one line of at most {MAX_KEY_CHARS} characters"}
        try:
            lines = self.env_path.read_text(encoding="utf-8-sig").splitlines() if self.env_path.exists() else []
        except UnicodeDecodeError:
            return 400, {"error": f"{self.env_path.name} is not UTF-8; save it as UTF-8 first"}
        new_line, out, done = f"{name}={value}", [], False
        for line in lines:
            if _env_name(line) == name.lower():
                if not done:
                    out.append(new_line)
                    done = True
                continue  # a second line for the same name would be confusing: drop it
            out.append(line)
        if not done:
            out.append(new_line)
        _atomic_write(self.env_path, "\n".join(out) + "\n")
        reply = {"saved": True, "key_present": True}
        if any(k.lower() == name.lower() and v for k, v in os.environ.items()):
            reply["note"] = f"{name} is also set in this shell's environment, which wins over .env"
        return 200, reply

    # ------------------------------------------------------------ testing the connection

    def test_connection(self) -> tuple[int, dict]:
        """One tiny request for role `coder` through a temporary usage proxy; ok/seconds/reply or an error."""
        result = {"ok": False, "provider": "", "seconds": 0, "reply": "", "error": ""}
        if self.env_error():
            return 200, {**result, "error": self.env_error()}
        try:
            settings = load_settings(self.config_path)
            chain = settings.chain("coder", self._key)
        except KeyError:
            return 200, {**result, "error": "no model is configured yet: fill in the model and press Save settings"}
        except (OSError, ValueError) as error:
            return 200, {**result, "error": f"{self.config_path.name} could not be read: {error}"}
        if not self._key(chain[0].key_env):
            return 200, {**result, "error": f"the key {chain[0].key_env} is not set: paste it and press Save key"}
        chain = [dataclasses.replace(p, timeout_s=min(p.timeout_s, TEST_CAP_S)) for p in chain]
        log = EventLog(None, echo=False)
        proxy = UsageProxy({"coder": chain}, log, key_lookup=self._key)
        outcome: dict = {}
        started = time.monotonic()
        proxy.start()
        try:
            ask = make_role_ask(proxy, "coder", settings.role("coder").model)

            def call() -> None:
                try:
                    outcome["reply"] = ask("setup", "You are a connection test.", TEST_PROMPT)
                except Exception as error:  # reported to the page, redacted
                    outcome["error"] = f"{type(error).__name__}: {error}"
            worker = threading.Thread(target=call, daemon=True)
            worker.start()
            worker.join(TEST_CAP_S)
        finally:
            proxy.stop()
        seconds = round(time.monotonic() - started, 1)
        used = [e.get("provider") for e in log.since(0) if e.get("type") == "llm_usage"]
        result.update(seconds=seconds, provider=(used[-1] if used else chain[0].name) or "")
        if "reply" in outcome:
            return 200, {**result, "ok": True, "reply": outcome["reply"].strip()[:TEST_REPLY_CHARS]}
        error = outcome.get("error") or f"no answer within {TEST_CAP_S} s"
        return 200, {**result, "error": self._scrub(error, chain)}

    def _key(self, name: str) -> str | None:
        try:
            return config.get_env(name, self.env_path)
        except config.EnvFileError:  # reported by env_error(); a key in it cannot be read
            return None

    def _scrub(self, text: str, chain: list[ModelRole]) -> str:
        """An error safe to show: no key values, URLs without userinfo or query strings, one short paragraph."""
        for provider in chain:
            key = self._key(provider.key_env)
            if key:
                text = text.replace(key, "***")
        return redact(text)[:600]

    # ------------------------------------------------------------ starting a run

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def request_start(self, body: dict, run_active: bool) -> tuple[int, dict]:
        """Validate a start, keep the problem statement in runs-input/, and queue it for the main thread."""
        repo = str(body.get("repo") or "").strip()
        problem = body.get("problem")
        problem = problem.strip() if isinstance(problem, str) else ""
        if not repo:
            return 400, {"error": "please give the repo (a GitHub URL or a local path)"}
        if len(repo) > MAX_TEXT_CHARS or "\n" in repo:
            return 400, {"error": "the repo must be one line"}
        if not problem:
            return 400, {"error": "please give the problem statement"}
        if len(problem) > MAX_PROBLEM_CHARS:
            return 400, {"error": f"the problem statement may be at most {MAX_PROBLEM_CHARS:,} characters"}
        with self._lock:
            if run_active or self._busy:
                return 409, {"error": "a run is already in progress"}
            self._busy = True
            self._status = {"phase": "queued", "error": "", "status": ""}
        try:
            self.inputs_dir.mkdir(parents=True, exist_ok=True)
            problem_file = self.inputs_dir / f"problem-{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 1000:03d}.md"
            _atomic_write(problem_file, problem)
        except OSError as error:
            self.finish(error=f"could not save the problem statement: {error}")
            return 500, {"error": f"could not save the problem statement: {error}"}
        self._starts.put(StartRequest(repo=repo, fork=False, problem=problem,  # the page always clones the given repo
                                      auto=bool(body.get("auto", True)), problem_file=problem_file))
        return 202, {"started": True, "problem_file": problem_file.name}

    def next_start(self, timeout: float | None) -> StartRequest | None:
        """The next queued start, or None after `timeout` seconds (0: do not wait)."""
        try:
            return self._starts.get(timeout=timeout) if timeout else self._starts.get_nowait()
        except queue.Empty:
            return None

    def status(self) -> dict:
        """Where the page's last start is: idle | queued | preparing | running | finished | failed."""
        with self._lock:
            return dict(self._status)

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._status = {"phase": phase, "error": "", "status": ""}

    def finish(self, status: str = "", error: str = "") -> None:
        """The run ended (`status`) or never started (`error`, shown on the page); a new start is allowed."""
        with self._lock:
            self._busy = False
            self._status = {"phase": "failed" if error else "finished", "error": error, "status": status}


# ---------------------------------------------------------------- validation

def _text(table: dict, key: str, what: str, required: bool = True) -> str:
    value = table.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise Invalid(f"{what} must be text")
    value = value.strip()
    if required and not value:
        raise Invalid(f"{what} is required")
    if len(value) > MAX_TEXT_CHARS or not _one_line(value):
        raise Invalid(f"{what} must be one line of at most {MAX_TEXT_CHARS} characters")
    return value


def _one_line(text: str) -> bool:
    """No control characters and no line break of any kind (str.splitlines also splits on \\x0b, \\x85, U+2028...)."""
    return len(text.splitlines()) <= 1 and not any(ord(c) < 32 or c == "\x7f" for c in text)


def _http_url(value: str, what: str) -> str:
    parts = urllib.parse.urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc or " " in value:
        raise Invalid(f"{what} must be an http(s) URL")
    return value


def _provider_fields(table, label: str) -> dict:
    """The page's model fields for one provider, validated, as factory.toml values."""
    if not isinstance(table, dict):
        raise Invalid(f"{label}: the model settings are missing")
    base_url = _http_url(_text(table, "base_url", f"{label} base_url"), f"{label} base_url")
    model = _text(table, "model", f"{label} model")
    key_env = _text(table, "key_env", f"{label} key variable name")
    if not KEY_NAME.match(key_env):
        raise Invalid(f"{label} key variable name must be letters, digits or _ (not starting with a digit)")
    try:
        timeout = int(table.get("timeout_s", DEFAULT_TIMEOUT_S))
    except (TypeError, ValueError):
        raise Invalid(f"{label} timeout_s must be a whole number of seconds") from None
    if not TIMEOUT_RANGE[0] <= timeout <= TIMEOUT_RANGE[1]:
        raise Invalid(f"{label} timeout_s must be between {TIMEOUT_RANGE[0]} and {TIMEOUT_RANGE[1]} seconds")
    reasoning = table.get("reasoning_tag") or ""
    if reasoning not in REASONING_TAGS:
        raise Invalid(f"{label} reasoning tag must be one of: none, think, thought")
    edit_format = table.get("edit_format") or "whole"
    if edit_format not in EDIT_FORMATS:
        raise Invalid(f"{label} edit format must be whole or diff")
    return {"base_url": base_url, "model": model, "key_env": key_env, "timeout_s": timeout,
            "reasoning_tag": reasoning, "edit_format": edit_format}


def _report_fields(table) -> dict:
    if table is None:
        table = {}
    if not isinstance(table, dict):
        raise Invalid("report settings must be an object")
    url = _text(table, "url", "report url", required=False)
    if url:
        _http_url(url, "report url")
    team = _text(table, "team", "team name", required=False) or "AutoMind"
    header = table.get("auth_header") or ""
    if not isinstance(header, str) or len(header) > MAX_KEY_CHARS or not _one_line(header.strip()):
        raise Invalid("the auth header must be one line: Header-Name: value")
    header = header.strip()
    if header and parse_auth_header(header) is None:
        raise Invalid('the auth header must look like "Header-Name: value"')
    return {"url": url, "team": team, "auth_header": header, "clear": bool(table.get("clear_auth_header"))}


# ---------------------------------------------------------------- updating factory.toml

def _apply(data: dict, primary: dict, backup: dict | None, report: dict) -> None:
    """Change only what the page manages: [providers.primary|backup], [models.default] and [report] fields."""
    providers = data.setdefault("providers", {})
    models = data.setdefault("models", {})
    old = models.get("default", {})
    edit_format = primary["edit_format"]
    # Prices and cooldown follow the model: from the old default's provider, then its inline values.
    previous = providers.get(old.get("provider"), {}) if old.get("provider") != PRIMARY else {}
    carried = {k: v for source in (previous, old) for k, v in source.items() if k in CARRIED_FIELDS}
    providers[PRIMARY] = _provider_table({**providers.get(PRIMARY, {}), **carried}, primary)
    if backup:
        providers[BACKUP] = _provider_table(providers.get(BACKUP, {}), backup)
    # The page's backup replaces the first fallback (the one it showed); further fallbacks are kept.
    further = [n for n in old.get("fallbacks", [])[1:] if n not in (PRIMARY, BACKUP)]
    kept = {k: v for k, v in old.items() if k not in PROVIDER_FIELDS + CARRIED_FIELDS + ("provider", "fallbacks")}
    models["default"] = {"provider": PRIMARY, "fallbacks": ([BACKUP] if backup else []) + further,
                         "edit_format": edit_format, **kept}
    section = data.setdefault("report", {})
    section["url"], section["team"] = report["url"], report["team"]
    if report["auth_header"]:
        section["auth_header"] = report["auth_header"]
    elif report["clear"]:
        section["auth_header"] = ""


def _provider_table(old: dict, fields: dict) -> dict:
    table = {**old, **fields}
    if not table.get("reasoning_tag"):
        table.pop("reasoning_tag", None)
    return table


def load_settings_text(text: str) -> Settings:
    """Check that a factory.toml text loads (raises ValueError when not)."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "factory.toml"
        path.write_text(text, encoding="utf-8", newline="\n")
        return load_settings(path)


def _atomic_write(path: Path, text: str) -> None:
    """Write to a temp file in the same folder, then swap it in: a crash never leaves half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False)
    try:
        with handle:
            handle.write(text)
        os.replace(handle.name, path)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise


def _env_name(line: str) -> str | None:
    """The lower-cased variable name of a `NAME=value` line in .env (as config.read_env_file reads it)."""
    line = line.strip()
    if not line or line.startswith("#") or "=" not in line:
        return None
    return line.split("=", 1)[0].strip().lower()


# ---------------------------------------------------------------- a small TOML writer

BARE_KEY = re.compile(r"^[A-Za-z0-9_-]+$")


def dumps_toml(data: dict) -> str:
    """Serialise strings, numbers, booleans, lists and nested tables as TOML (comments are not kept)."""
    lines: list[str] = []
    _write_table(data, [], lines)
    return "\n".join(lines).strip("\n") + "\n"


def _write_table(table: dict, path: list[str], lines: list[str]) -> None:
    scalars = {k: v for k, v in table.items() if not isinstance(v, dict)}
    tables = {k: v for k, v in table.items() if isinstance(v, dict)}
    if path and (scalars or not tables):
        lines.append("")
        lines.append("[" + ".".join(_key(p) for p in path) + "]")
    for key, value in scalars.items():
        lines.append(f"{_key(key)} = {_value(value)}")
    for key, value in tables.items():
        _write_table(value, path + [key], lines)


def _key(key: str) -> str:
    return key if BARE_KEY.match(key) else _string(key)


def _string(text: str) -> str:
    # JSON escapes are valid TOML basic-string escapes; TOML also forbids a raw DEL character.
    return json.dumps(text, ensure_ascii=False).replace("\x7f", "\\u007f")


def _value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "nan"
        if math.isinf(value):
            return "inf" if value > 0 else "-inf"
        return repr(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, list):
        return "[" + ", ".join(_value(v) for v in value) + "]"
    if isinstance(value, dict):  # a table inside a list
        return "{" + ", ".join(f"{_key(k)} = {_value(v)}" for k, v in value.items()) + "}"
    raise ValueError(f"cannot write a {type(value).__name__} value to factory.toml")

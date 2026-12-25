"""The Setup & Start page: settings, key and connection test over HTTP, and `automind.py ui`.

Every test uses temporary paths for factory.toml, .env and runs-input/: the real files are never touched.
"""
import json
import os
import threading
import tomllib
import urllib.error
import urllib.request

import pytest

import automind
import dashboard
from tests.v2.fixtures import make_python_repo
from tests.v2.test_usage_proxy import FakeUpstream
from v2 import setup_ui
from v2.settings import load_settings

SERVERS = []
KEY = "sk-very-secret-value-123"
AUTH = "X-Team-Token: header-secret-456"

EXISTING_TOML = """# a comment that may be lost
[providers.gemma]
base_url = "https://generativelanguage.googleapis.com/v1beta/openai/"
model = "gemma-4-31b-it"
key_env = "Gemini_API_Key"
reasoning_tag = "thought"
timeout_s = 200

[providers.ollama]
base_url = "http://localhost:11434/v1"
model = "qwen2.5-coder:7b"
key_env = "OLLAMA_API_KEY"
timeout_s = 900

[models.default]
provider = "gemma"
fallbacks = ["ollama"]
edit_format = "whole"
price_in_per_m = 0.5

[models.reviewer]
base_url = "http://reviewer/v1"
model = "rev"
key_env = "REV_KEY"

[commands]
install = ""
test = "python -m pytest -q"
lint = ""

[report]
url = "http://old-report/api"
interval_s = 120
team = "Old"
auth_header = "X-Old: keep-me"

[git]
merge_final = false
use_github_prs = true

[standards]
dir = "standards"
enabled = false

[limits]
max_tasks = 5
task_attempts = 2
review_reworks = 1
deadline_minutes = 140

[timeouts]
install_s = 700
test_s = 300
lint_s = 120
aider_s = 600
"""


@pytest.fixture(autouse=True)
def shut_servers_down():
    yield
    while SERVERS:
        SERVERS.pop().shutdown()


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    """Variables a test uses must come from its temporary .env, never from this machine's environment."""
    for name in list(os.environ):
        if name.upper() in {"OPENWEIGHT_API_KEY", "MY_KEY", "GEMINI_API_KEY", "OLLAMA_API_KEY", "REV_KEY"}:
            monkeypatch.delenv(name)


@pytest.fixture
def paths(tmp_path):
    return {"config": tmp_path / "factory.toml", "env": tmp_path / ".env", "inputs": tmp_path / "runs-input"}


@pytest.fixture
def service(paths):
    return setup_ui.SetupService(paths["config"], env_path=paths["env"], inputs_dir=paths["inputs"],
                                 example_path=paths["config"].parent / "no-example.toml")


@pytest.fixture
def site(service):
    """A dashboard with the setup page, served on a free port."""
    d = dashboard.Dashboard(lambda r, d: None, page="automind.html", setup=service)
    server = d.serve("127.0.0.1", 0)
    SERVERS.append(server)
    return d, f"http://127.0.0.1:{server.server_address[1]}"


def get(url: str, headers: dict | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def post(url: str, body, headers: dict | None = None, raw: bytes | None = None,
         timeout: float = 10) -> tuple[int, dict]:
    data = raw if raw is not None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def declared_length_status(url: str, path: str, length: int) -> int:
    """The status for a POST that announces `length` bytes (the server answers 413 before reading them)."""
    import http.client
    import urllib.parse
    parts = urllib.parse.urlsplit(url)
    connection = http.client.HTTPConnection(parts.hostname, parts.port, timeout=10)
    try:
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(length))
        connection.endheaders()
        return connection.getresponse().status
    finally:
        connection.close()


def model(**overrides) -> dict:
    values = {"base_url": "https://api.example.com/v1", "model": "open-model", "key_env": "MY_KEY",
              "timeout_s": 200, "reasoning_tag": "", "edit_format": "whole"}
    return {**values, **overrides}


def settings_body(**overrides) -> dict:
    body = {"primary": model(), "backup": None,
            "report": {"url": "http://report.example/api", "team": "Team A", "auth_header": ""}}
    return {**body, **overrides}


# ---------------------------------------------------------------- GET /api/setup

def test_get_setup_never_contains_the_key_or_the_auth_header(site, paths):
    paths["config"].write_text(EXISTING_TOML.replace("keep-me", "header-secret-456"), encoding="utf-8")
    paths["env"].write_text(f"gemini_api_key={KEY}\n", encoding="utf-8")
    d, url = site
    status, raw = get(url + "/api/setup")
    assert status == 200
    assert KEY.encode() not in raw and b"header-secret-456" not in raw
    view = json.loads(raw)
    primary = view["providers"][0]
    assert primary["model"] == "gemma-4-31b-it" and primary["key_env"] == "Gemini_API_Key"
    assert primary["key_present"] is True and primary["reasoning_tag"] == "thought"
    assert primary["edit_format"] == "whole" and primary["timeout_s"] == 200
    assert [f["model"] for f in view["fallbacks"]] == ["qwen2.5-coder:7b"]
    assert view["fallbacks"][0]["key_present"] is False
    assert view["report"] == {"url": "http://old-report/api", "team": "Old", "auth_header_set": True,
                              "interval_s": 120, "token_set": False}
    assert view["config_path"] == str(paths["config"]) and view["run_active"] is False


def test_get_setup_without_a_config_gives_defaults(site):
    d, url = site
    view = json.loads(get(url + "/api/setup")[1])
    primary = view["providers"][0]
    assert primary["key_env"] == "OPENWEIGHT_API_KEY" and primary["timeout_s"] == 200
    assert primary["edit_format"] == "whole" and primary["key_present"] is False
    assert view["fallbacks"] == [] and view["report"]["auth_header_set"] is False


def test_get_setup_reports_a_broken_config_instead_of_failing(site, paths):
    paths["config"].write_text("[models.default\nnot toml", encoding="utf-8")
    view = json.loads(get(site[1] + "/api/setup")[1])
    assert view["config_error"] and view["providers"][0]["key_env"] == "OPENWEIGHT_API_KEY"


# ---------------------------------------------------------------- POST /api/setup/save

@pytest.mark.parametrize("change, word", [
    ({"primary": model(base_url="ftp://x")}, "base_url"),
    ({"primary": model(base_url="not a url")}, "base_url"),
    ({"primary": model(model="  ")}, "model"),
    ({"primary": model(key_env="1BAD")}, "key"),
    ({"primary": model(key_env="BAD-NAME")}, "key"),
    ({"primary": model(timeout_s=10)}, "timeout"),
    ({"primary": model(timeout_s=4000)}, "timeout"),
    ({"primary": model(timeout_s="abc")}, "timeout"),
    ({"primary": model(reasoning_tag="<script>")}, "reasoning"),
    ({"primary": model(edit_format="udiff-evil")}, "edit"),
    ({"backup": model(base_url="javascript:alert(1)")}, "base_url"),
    ({"report": {"url": "file:///etc/passwd", "team": "T", "auth_header": ""}}, "report"),
    ({"report": {"url": "", "team": "T", "auth_header": "no colon here"}}, "header"),
    ({"report": {"url": "", "team": "T", "auth_header": "X-A: b\nX-B: c"}}, "header"),
    ({"primary": "nope"}, "primary"),
    ({"primary": model(model="a\u2028b")}, "model"),
    ({"report": {"url": "", "team": "T", "auth_header": "X-A: b\u2028X-B: c"}}, "header"),
    ({"report": {"url": "", "team": "T", "auth_header": "X-A: b\x0bX-B: c"}}, "header"),
    ({"report": {"url": "", "team": "T", "auth_header": "X-A: b\x85X-B: c"}}, "header"),
])
def test_save_validation_refuses_bad_values(site, paths, change, word):
    status, body = post(site[1] + "/api/setup/save", settings_body(**change))
    assert status == 400 and word in body["error"].lower()
    assert not paths["config"].exists()


def test_save_writes_a_loadable_config(site, paths):
    status, body = post(site[1] + "/api/setup/save", settings_body(
        backup=model(base_url="http://localhost:11434/v1", model="local", key_env="OLLAMA_API_KEY", timeout_s=900,
                     reasoning_tag="think"),
        report={"url": "http://report.example/api", "team": "Team A", "auth_header": AUTH}))
    assert status == 200 and body["saved"] is True
    settings = load_settings(paths["config"])
    coder = settings.chain("coder")
    assert [(p.name, p.model, p.timeout_s) for p in coder] == [("primary", "open-model", 200),
                                                               ("backup", "local", 900)]
    assert coder[0].edit_format == "whole" and coder[1].reasoning_tag == "think"
    assert settings.report.url == "http://report.example/api" and settings.report.team == "Team A"
    assert settings.report.auth_header == AUTH
    assert "header-secret-456" not in json.dumps(body)
    assert not paths["config"].with_name("factory.toml.bak").exists()  # nothing to back up the first time


def test_save_preserves_untouched_sections_and_keeps_a_backup(site, paths):
    paths["config"].write_text(EXISTING_TOML, encoding="utf-8")
    before = tomllib.loads(EXISTING_TOML)
    status, body = post(site[1] + "/api/setup/save", settings_body())
    assert status == 200
    after = tomllib.loads(paths["config"].read_text(encoding="utf-8"))
    for table in ("commands", "git", "standards", "limits", "timeouts"):
        assert after[table] == before[table]
    assert after["models"]["reviewer"] == before["models"]["reviewer"]
    assert after["providers"]["gemma"] == before["providers"]["gemma"]
    assert after["providers"]["ollama"] == before["providers"]["ollama"]
    assert after["report"]["auth_header"] == "X-Old: keep-me"  # no new value sent: kept
    assert after["report"]["interval_s"] == 120
    default = after["models"]["default"]
    assert default["provider"] == "primary" and default["edit_format"] == "whole"
    assert "price_in_per_m" not in default and after["providers"]["primary"]["price_in_per_m"] == 0.5  # moved
    assert default["fallbacks"] == []  # the page's backup replaces the first fallback; none was sent
    assert paths["config"].with_name("factory.toml.bak").read_text(encoding="utf-8") == EXISTING_TOML
    assert paths["config"].with_name("factory.toml.orig").read_text(encoding="utf-8") == EXISTING_TOML
    assert post(site[1] + "/api/setup/save", settings_body(primary=model(model="second")))[0] == 200
    assert paths["config"].with_name("factory.toml.orig").read_text(encoding="utf-8") == EXISTING_TOML  # kept once
    assert "open-model" in paths["config"].with_name("factory.toml.bak").read_text(encoding="utf-8")
    settings = load_settings(paths["config"])
    assert settings.role("coder").model == "second" and settings.role("reviewer").model == "rev"


def test_save_keeps_further_fallbacks_after_the_backup(site, paths):
    paths["config"].write_text(EXISTING_TOML.replace('fallbacks = ["ollama"]', 'fallbacks = ["gemma", "ollama"]'),
                               encoding="utf-8")
    assert post(site[1] + "/api/setup/save", settings_body(backup=model(model="b")))[0] == 200
    after = tomllib.loads(paths["config"].read_text(encoding="utf-8"))
    assert after["models"]["default"]["fallbacks"] == ["backup", "ollama"]


def test_save_replaces_inline_default_fields(site, paths):
    paths["config"].write_text('[models.default]\nbase_url = "http://old/v1"\nmodel = "old"\nkey_env = "OLD"\n'
                               'edit_format = "diff"\ntimeout_s = 600\n', encoding="utf-8")
    assert post(site[1] + "/api/setup/save", settings_body())[0] == 200
    role = load_settings(paths["config"]).role("coder")
    assert (role.base_url, role.model, role.key_env, role.timeout_s, role.edit_format) == \
        ("https://api.example.com/v1", "open-model", "MY_KEY", 200, "whole")


def test_save_can_clear_the_auth_header(site, paths):
    paths["config"].write_text(EXISTING_TOML, encoding="utf-8")
    body = settings_body(report={"url": "", "team": "T", "auth_header": "", "clear_auth_header": True})
    assert post(site[1] + "/api/setup/save", body)[0] == 200
    assert load_settings(paths["config"]).report.auth_header == ""


def test_save_starts_from_the_example_when_there_is_no_config(paths):
    example = paths["config"].parent / "example.toml"
    example.write_text(EXISTING_TOML, encoding="utf-8")
    service = setup_ui.SetupService(paths["config"], env_path=paths["env"], inputs_dir=paths["inputs"],
                                    example_path=example)
    assert service.save(settings_body())[0] == 200
    assert load_settings(paths["config"]).limits.max_tasks == 5


# ---------------------------------------------------------------- the TOML writer

def test_toml_writer_round_trip():
    data = tomllib.loads(EXISTING_TOML)
    data["odd"] = {"quote\"key": 'a "quoted" \\ back\nslash\ttab\x7f\x01', "unicode": "café ✓",
                   "float": 1.5, "neg": -3, "flag": False, "empty": [], "nums": [1, 2],
                   "nested": {"deep": {"x": "y"}}}
    text = setup_ui.dumps_toml(data)
    assert tomllib.loads(text) == data


def test_toml_writer_refuses_unknown_types():
    import datetime
    with pytest.raises(ValueError):
        setup_ui.dumps_toml({"when": datetime.date(2026, 1, 1)})


# ---------------------------------------------------------------- POST /api/setup/key

def test_key_save_appends_and_never_echoes_the_value(site, paths):
    paths["env"].write_text("# my keys\nOTHER=1\n", encoding="utf-8")
    status, body = post(site[1] + "/api/setup/key", {"key_env": "MY_KEY", "value": KEY})
    assert status == 200 and body == {"saved": True, "key_present": True}
    assert paths["env"].read_text(encoding="utf-8") == f"# my keys\nOTHER=1\nMY_KEY={KEY}\n"
    view = get(site[1] + "/api/setup")[1]
    assert KEY.encode() not in view


def test_key_save_replaces_the_line_case_insensitively(site, paths):
    paths["env"].write_text("A=1\nmy_key=old\nB=2\nMY_KEY=older\n", encoding="utf-8")
    assert post(site[1] + "/api/setup/key", {"key_env": "MY_KEY", "value": "  new-value  "})[0] == 200
    assert paths["env"].read_text(encoding="utf-8") == "A=1\nMY_KEY=new-value\nB=2\n"
    assert [p.name for p in paths["env"].parent.iterdir() if p.name.startswith(".env")] == [".env"]  # no temp left


def test_save_moves_inline_prices_to_the_provider(site, paths):
    paths["config"].write_text('[models.default]\nbase_url = "http://old/v1"\nmodel = "old"\nkey_env = "OLD"\n'
                               'price_in_per_m = 0.2\nprice_out_per_m = 0.8\ncooldown_s = 120\n', encoding="utf-8")
    assert post(site[1] + "/api/setup/save", settings_body())[0] == 200
    after = tomllib.loads(paths["config"].read_text(encoding="utf-8"))
    assert set(after["models"]["default"]) == {"provider", "fallbacks", "edit_format"}
    role = load_settings(paths["config"]).role("coder")
    assert (role.price_in_per_m, role.price_out_per_m, role.cooldown_s) == (0.2, 0.8, 120)


def test_get_setup_lists_role_overrides(site, paths):
    paths["config"].write_text(EXISTING_TOML, encoding="utf-8")
    assert json.loads(get(site[1] + "/api/setup")[1])["overrides"] == ["reviewer"]
    assert b"override" in get(site[1] + "/setup")[1]


def test_a_utf16_env_file_is_reported_not_a_dropped_connection(site, service, paths):
    paths["env"].write_text("MY_KEY=abc\n", encoding="utf-16")  # what PowerShell 5.1 `>` writes
    _saved_config(service, "http://127.0.0.1:9/v1")
    status, raw = get(site[1] + "/api/setup")
    view = json.loads(raw)
    assert status == 200 and "UTF-8" in view["config_error"] and view["providers"][0]["key_present"] is False
    status, body = post(site[1] + "/api/setup/test", {})
    assert status == 200 and body["ok"] is False and "UTF-8" in body["error"]
    assert post(site[1] + "/api/setup/key", {"key_env": "MY_KEY", "value": "v"})[0] == 400


def test_key_save_creates_the_env_file(site, paths):
    assert post(site[1] + "/api/setup/key", {"key_env": "MY_KEY", "value": "v"})[0] == 200
    assert paths["env"].read_text(encoding="utf-8") == "MY_KEY=v\n"


def test_key_save_is_atomic(service, paths, monkeypatch):
    paths["env"].write_text("MY_KEY=old\n", encoding="utf-8")
    replaced, real_replace = [], os.replace

    def replace(src, dst):  # the new content is written to a temp file next to .env, then swapped in
        replaced.append((src, dst, open(src, encoding="utf-8").read(), paths["env"].read_text(encoding="utf-8")))
        real_replace(src, dst)
    monkeypatch.setattr(setup_ui.os, "replace", replace)
    assert service.save_key({"key_env": "MY_KEY", "value": "new"})[0] == 200
    assert len(replaced) == 1 and str(replaced[0][1]) == str(paths["env"])
    assert replaced[0][2:] == ("MY_KEY=new\n", "MY_KEY=old\n")
    assert paths["env"].read_text(encoding="utf-8") == "MY_KEY=new\n"


@pytest.mark.parametrize("body", [
    {"key_env": "1BAD", "value": "v"},
    {"key_env": "A B", "value": "v"},
    {"key_env": "X" * 65, "value": "v"},
    {"key_env": "MY_KEY", "value": ""},
    {"key_env": "MY_KEY", "value": "   "},
    {"key_env": "MY_KEY", "value": "a\nB=evil"},
    {"key_env": "MY_KEY", "value": "a\rb"},
    {"key_env": "MY_KEY", "value": "x" * 4097},
    {"key_env": "MY_KEY", "value": 123},
    {"key_env": "MY_KEY", "value": "a\u2028OTHER_KEY=evil"},
    {"key_env": "MY_KEY", "value": "a\x0bOTHER_KEY=evil"},
    {"key_env": "MY_KEY", "value": "a\x85OTHER_KEY=evil"},
    {"key_env": "MY_KEY", "value": "a\x1cOTHER_KEY=evil"},
    {"key_env": "MY_KEY", "value": "a\x7fb"},
])
def test_key_validation(site, paths, body):
    status, reply = post(site[1] + "/api/setup/key", body)
    assert status == 400 and "error" in reply
    assert not paths["env"].exists()


# ---------------------------------------------------------------- POST /api/setup/test

def _saved_config(service, base_url: str, **extra) -> None:
    assert service.save(settings_body(primary=model(base_url=base_url, **extra), report={
        "url": "", "team": "T", "auth_header": ""}))[0] == 200


def test_connection_ok(site, service, paths, monkeypatch):
    upstream = FakeUpstream(body={"model": "m", "choices": [{"message": {"content": "OK" + " padding" * 20}}],
                                  "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    stopped = _track_proxy_stops(monkeypatch)
    try:
        _saved_config(service, upstream.base_url)
        paths["env"].write_text(f"MY_KEY={KEY}\n", encoding="utf-8")
        status, body = post(site[1] + "/api/setup/test", {}, timeout=30)
    finally:
        upstream.close()
    assert status == 200 and body["ok"] is True and body["error"] == ""
    assert body["provider"] == "primary" and body["reply"].startswith("OK") and len(body["reply"]) <= 40
    assert isinstance(body["seconds"], (int, float))
    assert upstream.seen[0]["auth"] == f"Bearer {KEY}"
    assert b"Reply with exactly: OK" in upstream.seen[0]["body"]
    assert KEY not in json.dumps(body) and stopped == [True]


def test_connection_error_is_readable_and_redacted(site, service, paths, monkeypatch):
    upstream = FakeUpstream(status=401, body={"error": {"message": f"bad key {KEY} see https://x.example/a?token=zzz"}})
    stopped = _track_proxy_stops(monkeypatch)
    try:
        _saved_config(service, upstream.base_url)
        paths["env"].write_text(f"MY_KEY={KEY}\n", encoding="utf-8")
        status, body = post(site[1] + "/api/setup/test", {}, timeout=30)
    finally:
        upstream.close()
    assert status == 200 and body["ok"] is False and body["error"]
    assert KEY not in body["error"] and "token=zzz" not in body["error"]
    assert stopped == [True]


def test_connection_without_a_key_says_so(site, service):
    _saved_config(service, "http://127.0.0.1:9/v1")
    status, body = post(site[1] + "/api/setup/test", {})
    assert status == 200 and body["ok"] is False and "MY_KEY" in body["error"]


def test_connection_without_settings_says_so(site):
    status, body = post(site[1] + "/api/setup/test", {})
    assert status == 200 and body["ok"] is False and "save" in body["error"].lower()


def _track_proxy_stops(monkeypatch) -> list:
    stopped = []
    real_stop = setup_ui.UsageProxy.stop

    def stop(self):
        stopped.append(True)
        real_stop(self)
    monkeypatch.setattr(setup_ui.UsageProxy, "stop", stop)
    return stopped


# ---------------------------------------------------------------- POST /api/setup/start

def test_start_validation(site):
    d, url = site
    assert post(url + "/api/setup/start", {"repo": "", "problem": "x"})[0] == 400
    assert post(url + "/api/setup/start", {"repo": "r", "problem": "   "})[0] == 400
    assert post(url + "/api/setup/start", {"repo": "r", "problem": "x" * 60_001})[0] == 400
    assert d.setup.next_start(timeout=0) is None


def test_start_is_refused_while_a_run_is_active(site):
    d, url = site
    d.running = True
    status, body = post(url + "/api/setup/start", {"repo": "r", "problem": "x"})
    assert status == 409 and "already" in body["error"]


def test_start_hands_the_request_to_the_main_thread(site, paths):
    d, url = site
    problem = "Build a tip calculator ✓\nwith tests"
    status, body = post(url + "/api/setup/start", {"repo": "https://github.com/o/r", "fork": True,
                                                   "problem": problem, "auto": False})
    assert status == 202 and body["started"] is True
    request = d.setup.next_start(timeout=1)
    assert (request.repo, request.fork, request.problem, request.auto) == ("https://github.com/o/r", False,
                                                                           problem, False)
    assert request.problem_file.parent == paths["inputs"]
    assert request.problem_file.read_text(encoding="utf-8") == problem
    assert post(url + "/api/setup/start", {"repo": "r", "problem": "x"})[0] == 409  # still being prepared
    assert json.loads(get(url + "/api/setup")[1])["run_active"] is True


def test_a_large_problem_statement_fits(site):
    d, url = site
    body = json.dumps({"repo": "r", "problem": "é" * 60_000}, ensure_ascii=False).encode("utf-8")  # as the page sends
    assert post(url + "/api/setup/start", None, raw=body)[0] == 202


# ---------------------------------------------------------------- HTTP checks and the page

def test_setup_posts_check_host_origin_type_and_size(site):
    d, url = site
    assert post(url + "/api/setup/key", {"key_env": "A", "value": "v"}, {"Origin": "http://evil.example"})[0] == 403
    assert post(url + "/api/setup/save", {}, {"Host": "evil.example:80"})[0] == 403
    assert post(url + "/api/setup/save", None, {"Content-Type": "text/plain"}, raw=b"{}")[0] == 415
    assert declared_length_status(url, "/api/setup/start", 256_001) == 413
    assert declared_length_status(url, "/api/change-request", 64_001) == 413  # elsewhere: unchanged
    assert declared_length_status(url, "/api/change-request", 70_000) == 413
    assert get(url + "/api/setup", {"Host": "evil.example"})[0] == 403


def test_setup_endpoints_need_the_setup_page():
    d = dashboard.Dashboard(lambda r, d: None, page="automind.html")
    server = d.serve("127.0.0.1", 0)
    SERVERS.append(server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    assert get(url + "/api/setup")[0] == 404
    assert post(url + "/api/setup/save", {})[0] == 404
    assert b"/api/change-request" in get(url + "/")[1]  # `/` stays the live page


def test_root_serves_the_setup_page_until_a_run_is_attached(site, tmp_path):
    d, url = site
    status, page = get(url + "/")
    assert status == 200 and b"Setup" in page and b"/api/setup/start" in page
    assert b"/api/change-request" in get(url + "/live")[1]
    assert json.loads(get(url + "/api/state")[1])["setup"] is True
    from v2.runctx2 import RunV2
    from v2.settings import Settings
    d.attach_v2(RunV2.create(make_python_repo(tmp_path), Settings(), {}, echo=False, run_id="T"))
    assert b"/api/change-request" in get(url + "/")[1]
    assert b"/api/setup/start" in get(url + "/setup")[1]


def test_setup_page_renders_text_only():
    page = (dashboard.UI_DIR / "setup.html").read_text(encoding="utf-8")
    assert "innerHTML" not in page and "outerHTML" not in page and "insertAdjacentHTML" not in page
    assert 'src="http' not in page and 'href="http' not in page
    assert "<script src" not in page and "<link " not in page  # no external resources
    assert 'type: "password"' in page  # API key boxes are password fields


# ---------------------------------------------------------------- `automind.py ui`

@pytest.fixture
def ui_cli(tmp_path, monkeypatch, paths):
    """`automind.main(["ui", ...])` on a free port, no browser, temp .env and runs-input."""
    monkeypatch.setattr(automind.config, "ROOT", tmp_path)
    monkeypatch.setattr(automind, "WORKSPACES", tmp_path / "workspaces")
    opened, servers = [], []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    real_serve = dashboard.Dashboard.serve

    def serve_on_free_port(self, host, port):
        server = real_serve(self, host, 0)
        servers.append((self, server))
        SERVERS.append(server)
        return server
    monkeypatch.setattr(dashboard.Dashboard, "serve", serve_on_free_port)
    return opened, servers


def test_ui_command_serves_the_setup_page_and_stops_on_ctrl_c(ui_cli, paths, monkeypatch, capsys):
    opened, servers = ui_cli
    seen = {}

    def next_start(setup):
        url = f"http://127.0.0.1:{servers[-1][1].server_address[1]}"
        seen["page"] = get(url + "/")[1]
        seen["setup"] = json.loads(get(url + "/api/setup")[1])
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "next_start_request", next_start)
    assert automind.main(["ui", "--config", str(paths["config"])]) == 0
    assert len(opened) == 1 and b"/api/setup/start" in seen["page"]
    assert seen["setup"]["config_path"] == str(paths["config"])
    assert servers[-1][0].setup.env_path == paths["config"].parent / ".env"
    assert servers[-1][0].setup.inputs_dir == paths["config"].parent / "runs-input"


def test_ui_command_runs_a_start_request_through_the_shared_runner(ui_cli, paths, tmp_path, monkeypatch):
    opened, servers = ui_cli
    repo = make_python_repo(tmp_path / "work")
    toml = paths["config"]
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n'
                    '[git]\nuse_github_prs = false\n', encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    seen = {}

    class Proxy:
        def __init__(self, roles, log):
            self.stopped = False

        def start(self):
            pass

        def stop(self):
            self.stopped = True

    def fake_run_v2(repo_dir, problem, settings, asks, engine, github, human, reporter=None, **kw):
        seen.update(repo=repo_dir, problem=problem, human=human, github=github, proxy=kw["proxy"])
        return "DONE"

    monkeypatch.setattr(automind, "UsageProxy", Proxy)
    monkeypatch.setattr(automind, "AiderEngine", lambda settings, proxy: "aider")
    monkeypatch.setattr(automind, "make_role_ask", lambda proxy, role, model: "ask")
    monkeypatch.setattr(automind, "run_v2", fake_run_v2)
    requests = [setup_ui.StartRequest(repo=str(repo), fork=False, problem="Add mul", auto=True,
                                      problem_file=tmp_path / "p.md"),
                setup_ui.StartRequest(repo=str(tmp_path / "missing"), fork=False, problem="x", auto=True,
                                      problem_file=tmp_path / "p.md")]
    phases = []

    def next_start(setup):
        phases.append(setup.status())
        if requests:
            return requests.pop(0)
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "next_start_request", next_start)
    assert automind.main(["ui", "--no-browser", "--config", str(toml)]) == 0
    assert opened == []
    assert seen["repo"] == repo.resolve() and seen["problem"] == "Add mul" and seen["human"] is None
    assert seen["github"] is None and seen["proxy"].stopped
    assert phases[1] == {"phase": "finished", "error": "", "status": "DONE"}
    assert phases[2]["phase"] == "failed" and "could not prepare the repo" in phases[2]["error"]


def test_ui_start_refuses_a_dirty_repo_with_a_readable_error(ui_cli, paths, tmp_path, monkeypatch):
    repo = make_python_repo(tmp_path / "work")
    (repo / "calc.py").write_text("changed\n", encoding="utf-8")
    paths["config"].write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n',
                               encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    phases = []
    requests = [setup_ui.StartRequest(repo=str(repo), fork=False, problem="x", auto=True,
                                      problem_file=tmp_path / "p.md")]

    def next_start(setup):
        phases.append(setup.status())
        if requests:
            return requests.pop(0)
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "next_start_request", next_start)
    assert automind.main(["ui", "--no-browser", "--config", str(paths["config"])]) == 0
    assert phases[-1]["phase"] == "failed" and "uncommitted changes" in phases[-1]["error"]


def test_ui_start_on_page_asks_on_the_page_when_not_hands_off(ui_cli, paths, tmp_path, monkeypatch):
    repo = make_python_repo(tmp_path / "work")
    paths["config"].write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n'
                               '[git]\nuse_github_prs = false\n', encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    seen = {}

    def fake_launch_execute(dash, repo_dir, problem, settings, execute, auto):
        seen["auto"] = auto
        return "DONE"
    monkeypatch.setattr(automind, "run_on_dashboard", fake_launch_execute)
    requests = [setup_ui.StartRequest(repo=str(repo), fork=False, problem="x", auto=False,
                                      problem_file=tmp_path / "p.md")]

    def next_start(setup):
        if requests:
            return requests.pop(0)
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "next_start_request", next_start)
    assert automind.main(["ui", "--no-browser", "--config", str(paths["config"])]) == 0
    assert seen["auto"] is False


def test_ctrl_c_during_a_page_run_reports_interrupted(ui_cli, paths, tmp_path, monkeypatch, capsys):
    repo = make_python_repo(tmp_path / "work")
    paths["config"].write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n',
                               encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "run_on_dashboard", interrupted)
    requests = [setup_ui.StartRequest(repo=str(repo), fork=False, problem="x", auto=True,
                                      problem_file=tmp_path / "p.md")]
    monkeypatch.setattr(automind, "next_start_request", lambda setup: requests.pop(0))
    assert automind.main(["ui", "--no-browser", "--config", str(paths["config"])]) == 130
    assert automind.INTERRUPTED in capsys.readouterr().out


def test_next_start_request_waits_in_short_steps(service):
    threading.Timer(0.2, lambda: service.request_start({"repo": "r", "problem": "p"}, run_active=False)).start()
    request = automind.next_start_request(service)
    assert request.repo == "r" and request.auto is True and request.fork is False


def test_a_missing_local_folder_is_refused_without_cloning(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(automind, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    toml = tmp_path / "f.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n', encoding="utf-8")
    missing = tmp_path / "no-such-repo"
    assert automind.main(["run", "--repo", str(missing), "--problem", "x", "--config", str(toml)]) == 2
    assert "no such folder" in capsys.readouterr().out and not missing.exists()
    assert not automind.looks_like_a_missing_folder("https://github.com/o/r")
    assert not automind.looks_like_a_missing_folder("owner/name")
    assert automind.looks_like_a_missing_folder("./nope-" + "x" * 8)


def test_a_broken_config_is_refused_readably(tmp_path, capsys):
    toml = tmp_path / "f.toml"
    toml.write_text("[models.default\n", encoding="utf-8")
    assert automind.main(["run", "--repo", str(tmp_path), "--problem", "x", "--config", str(toml)]) == 2
    assert "could not read" in capsys.readouterr().out


def _ui_with_requests(monkeypatch, requests: list) -> list:
    phases = []

    def next_start(setup):
        phases.append(setup.status())
        if requests:
            return requests.pop(0)
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "next_start_request", next_start)
    return phases


def test_an_unexpected_error_while_starting_keeps_the_page_up(ui_cli, paths, tmp_path, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(automind, "prepare_run", broken)
    request = setup_ui.StartRequest(repo="r", fork=False, problem="x", auto=True, problem_file=tmp_path / "p.md")
    phases = _ui_with_requests(monkeypatch, [request])
    assert automind.main(["ui", "--no-browser", "--config", str(paths["config"])]) == 0
    assert phases[-1]["phase"] == "failed" and "disk full" in phases[-1]["error"]


def test_ctrl_c_while_preparing_the_repo_says_no_run_started(ui_cli, paths, tmp_path, monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "prepare_run", interrupted)
    request = setup_ui.StartRequest(repo="r", fork=False, problem="x", auto=True, problem_file=tmp_path / "p.md")
    _ui_with_requests(monkeypatch, [request])
    assert automind.main(["ui", "--no-browser", "--config", str(paths["config"])]) == 130
    out = capsys.readouterr().out
    assert "Stopped before the run started." in out and automind.INTERRUPTED not in out


# ---------------------------------------------------------------- output cap, same-model note, keep awake

@pytest.mark.parametrize("before", [
    '[models.default]\nbase_url = "http://old/v1"\nmodel = "old"\nkey_env = "OLD"\nmax_tokens = 9000\n',
    '[providers.gemma]\nbase_url = "http://old/v1"\nmodel = "old"\nkey_env = "OLD"\nmax_tokens = 9000\n'
    '[models.default]\nprovider = "gemma"\n'])
def test_save_keeps_the_output_cap(site, paths, before):
    paths["config"].write_text(before, encoding="utf-8")
    assert post(site[1] + "/api/setup/save", settings_body())[0] == 200
    assert post(site[1] + "/api/setup/save", settings_body())[0] == 200
    assert load_settings(paths["config"]).role("coder").max_tokens == 9000


@pytest.mark.parametrize("reviewer, warned", [("", True), ('[models.reviewer]\nbase_url = "http://y"\nmodel = "r"\n'
                                                           'key_env = "K"\n', False)])
def test_a_real_run_is_kept_awake_and_warns_about_a_shared_model(tmp_path, monkeypatch, capsys, reviewer, warned):
    import contextlib
    repo = make_python_repo(tmp_path / "work")
    toml = tmp_path / "factory.toml"
    toml.write_text('[models.default]\nbase_url = "http://x"\nmodel = "m"\nkey_env = "K"\n' + reviewer
                    + "[git]\nuse_github_prs = false\n", encoding="utf-8")
    monkeypatch.setattr(automind.config, "get_env", lambda name: "set")
    steps = []

    @contextlib.contextmanager
    def fake_awake(log=None):
        steps.append("awake")
        try:
            yield
        finally:
            steps.append("released")

    def crash(*args, **kwargs):
        steps.append("run")
        raise RuntimeError("boom")
    monkeypatch.setattr(automind, "keep_awake", fake_awake)
    monkeypatch.setattr(automind, "run_v2", crash)
    prepared = automind.prepare_run(toml, str(repo), False, lambda: "Add mul")
    assert ("same model (m)" in capsys.readouterr().out) is warned
    assert steps == []  # nothing is held before the run starts
    with pytest.raises(RuntimeError):
        prepared.execute(None, None)
    assert steps == ["awake", "run", "released"]

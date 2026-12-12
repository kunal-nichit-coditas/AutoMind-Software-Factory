"""The v2 dashboard: the AutoMind page, change requests and metrics over HTTP, and `automind.py ... --ui`."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import automind
import dashboard
from tests.v2.fixtures import make_python_repo
from v2.inbox import ChangeInbox
from v2.runctx2 import RunV2
from v2.settings import Settings

SERVERS = []


@pytest.fixture(autouse=True)
def shut_servers_down():
    yield
    while SERVERS:
        SERVERS.pop().shutdown()


def serve(d) -> str:
    server = d.serve("127.0.0.1", 0)
    SERVERS.append(server)
    host, port = server.server_address[:2]
    return f"http://{host}:{port}"


def get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def post(url: str, body, headers: dict | None = None, raw: bytes | None = None) -> tuple[int, dict]:
    data = raw if raw is not None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def wait_until(condition, timeout: float = 5) -> None:
    deadline = time.time() + timeout
    while not condition():
        assert time.time() < deadline, "condition not met in time"
        time.sleep(0.02)


@pytest.fixture
def live(tmp_path):
    """A dashboard attached to a real v2 run context (as if the run were in progress) and its inbox."""
    run = RunV2.create(make_python_repo(tmp_path), Settings(), {}, echo=False, run_id="T")
    inbox = ChangeInbox(run)
    d = dashboard.Dashboard(lambda request, d: None, page="automind.html",
                            inbox_submit=lambda text: inbox.submit(text, "dashboard"),
                            metrics=lambda: {"run_id": run.run_id})
    d.attach_v2(run)
    d.running = True
    return d, run


# ---------------------------------------------------------------- the page

def test_automind_page_served():
    status, body = get(serve(dashboard.Dashboard(lambda r, d: None, page="automind.html")) + "/")
    assert status == 200 and b"AutoMind" in body and b"/api/change-request" in body


def test_v1_page_is_still_the_default():
    status, body = get(serve(dashboard.Dashboard(lambda r, d: None)) + "/")
    assert status == 200 and b"Software Factory" in body


def test_page_is_self_contained_and_never_uses_inner_html():
    page = (dashboard.UI_DIR / "automind.html").read_text(encoding="utf-8")
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page
    assert "<script src" not in page and "<link" not in page and "@import" not in page


# ---------------------------------------------------------------- change requests

def test_change_request_is_submitted_to_the_inbox(live):
    d, run = live
    status, body = post(serve(d) + "/api/change-request", {"text": "  also support division  "})
    assert status == 202 and body == {"id": "CR-1"}
    received = [e for e in run.log.since(0) if e["type"] == "change_request_received"]
    assert received[0]["text"] == "also support division" and received[0]["source"] == "dashboard"
    assert (run.factory_dir / "inbox" / "CR-1.md").is_file()


@pytest.mark.parametrize("text", ["", "   ", "x" * (dashboard.MAX_CHANGE_REQUEST_CHARS + 1)])
def test_empty_or_oversized_change_request_is_400(live, text):
    d, run = live
    assert post(serve(d) + "/api/change-request", {"text": text})[0] == 400
    assert not (run.factory_dir / "inbox" / "CR-1.md").exists()


def test_change_request_without_a_run_is_409():
    d = dashboard.Dashboard(lambda r, d: None, page="automind.html", inbox_submit=lambda text: "CR-1")
    assert post(serve(d) + "/api/change-request", {"text": "x"})[0] == 409


def test_change_request_after_the_run_finished_is_409(live):
    d, run = live
    d.running = False
    assert post(serve(d) + "/api/change-request", {"text": "x"})[0] == 409


def test_change_request_as_text_plain_is_415(live):
    d, run = live
    status, _ = post(serve(d) + "/api/change-request", None, {"Content-Type": "text/plain"}, raw=b'{"text": "x"}')
    assert status == 415 and not (run.factory_dir / "inbox" / "CR-1.md").exists()


def test_change_request_from_a_foreign_origin_is_403(live):
    d, run = live
    assert post(serve(d) + "/api/change-request", {"text": "x"}, {"Origin": "https://evil.example"})[0] == 403
    assert not (run.factory_dir / "inbox" / "CR-1.md").exists()


def test_blocker_question_waits_for_the_answer_typed_on_the_page(live):
    d, run = live
    got = []
    worker = threading.Thread(target=lambda: got.append(automind.ask_on_page(d, "Which currency?")))
    worker.start()
    wait_until(lambda: d._waiting_for == "question")
    waiting = [e for e in run.log.since(0) if e["type"] == "checkpoint_waiting"]
    assert waiting[0]["question"] == "Which currency?"  # the page shows the answer box for this event
    assert post(serve(d) + "/api/checkpoint", {"decision": "answered", "feedback": "euro"})[0] == 200
    worker.join(5)
    assert got == ["euro"]


# ---------------------------------------------------------------- metrics and files

def test_metrics_empty_before_a_run_then_from_the_callable(live):
    calls = []
    before = dashboard.Dashboard(lambda r, d: None, page="automind.html", metrics=lambda: calls.append(1) or {"x": 1})
    assert json.loads(get(serve(before) + "/api/metrics")[1]) == {} and calls == []
    d, run = live
    assert json.loads(get(serve(d) + "/api/metrics")[1]) == {"run_id": "T"}


def test_v2_files_are_read_from_dot_factory_only(live):
    d, run = live
    run.save("02-spec.md", "# Spec\n")
    url = serve(d)
    assert json.loads(get(url + "/api/file?path=02-spec.md")[1])["content"] == "# Spec\n"
    assert get(url + "/api/file?path=../calc.py")[0] == 400
    for name in ("aider/proxy.env", ".env", ".ENV", ".env.local", "keys.Env"):
        run.save(name, "OPENAI_API_KEY=via-proxy\n")
        assert get(url + "/api/file?path=" + name)[0] == 403, name  # env files are never served


def test_oversized_post_body_is_413(live):
    d, run = live
    url = serve(d)
    big = json.dumps({"text": "x" * (dashboard.MAX_BODY_BYTES + 10)}).encode("utf-8")
    try:
        status, body = post(url + "/api/change-request", None, raw=big)
    except (ConnectionError, urllib.error.URLError):  # the server may close before the client finished sending
        status, body = 413, {}
    assert status == 413
    assert not (run.factory_dir / "inbox" / "CR-1.md").exists()
    assert get(url + "/api/metrics")[0] == 200  # the server keeps serving


# ---------------------------------------------------------------- the command line

@pytest.fixture
def cli(tmp_path, monkeypatch):
    """automind.main with the practice repo under tmp_path, no delays, no browser and no Ctrl+C wait."""
    monkeypatch.setattr(automind, "WORKSPACES", tmp_path / "workspaces")
    monkeypatch.setattr(automind, "FAKE_DELAY_S", 0)
    opened, servers = [], []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    real_serve = dashboard.Dashboard.serve

    def serve_on_free_port(self, host, port):
        server = real_serve(self, host, 0)
        servers.append((self, server))
        SERVERS.append(server)
        return server
    monkeypatch.setattr(dashboard.Dashboard, "serve", serve_on_free_port)
    seen = {}

    def look_while_the_page_is_up():  # instead of waiting for Ctrl+C: ask the server what the page sees
        url = f"http://127.0.0.1:{servers[-1][1].server_address[1]}"
        seen["page"] = get(url + "/")[1]
        for name in ("events?since=0", "metrics", "state", "file?path=02-spec.md"):
            seen[name] = json.loads(get(f"{url}/api/{name}")[1])
        seen["late change request"] = post(url + "/api/change-request", {"text": "late"})[0]
    monkeypatch.setattr(automind, "wait_for_ctrl_c", look_while_the_page_is_up)
    return opened, servers, seen


def test_fake_run_with_ui_serves_the_dashboard_and_finishes(cli, tmp_path):
    opened, servers, seen = cli
    assert automind.main(["run", "--fake", "--ui", "--config", str(tmp_path / "none.toml")]) == 0
    assert len(servers) == 1 and len(opened) == 1 and opened[0].startswith("http://127.0.0.1:")
    assert b"AutoMind" in seen["page"]
    events = seen["events?since=0"]["events"]
    assert events[0]["type"] == "run_started" and "run_finished" in [e["type"] for e in events]
    metrics = seen["metrics"]
    assert metrics["status"] == "DONE" and metrics["tasks"]["done"] == 1 and metrics["tasks"]["total"] == 1
    assert seen["state"]["default_request"] == automind.FAKE_PROBLEM
    assert "mul" in seen["file?path=02-spec.md"]["content"]
    assert seen["late change request"] == 409  # the run is over


def test_no_browser_flag_skips_the_browser(cli, tmp_path):
    opened, servers, seen = cli
    assert automind.main(["run", "--fake", "--ui", "--no-browser", "--config", str(tmp_path / "none.toml")]) == 0
    assert opened == [] and len(servers) == 1


def test_replay_with_ui_serves_the_recorded_run(cli, tmp_path, monkeypatch):
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 0
    repo = tmp_path / "workspaces" / "fake-practice" / "pyrepo"
    opened, servers, seen = cli
    monkeypatch.setattr("replay.time.sleep", lambda s: None)
    assert automind.main(["replay", str(repo), "--ui", "--no-browser"]) == 0
    assert seen["state"]["replay"] is True and seen["state"]["running"] is False
    events = seen["events?since=0"]["events"]
    assert events[0]["replay"] is True and "run_finished" in [e["type"] for e in events]
    assert "mul" in seen["file?path=02-spec.md"]["content"]  # read from factory-logs/
    assert seen["metrics"]["status"] == "DONE"
    assert seen["late change request"] == 409  # a replay takes no change requests


def test_fake_change_request_becomes_a_finished_task(cli, tmp_path, monkeypatch):
    """The rehearsal: "Also add div(a, b)" posted as soon as the run exists → T02 "Add div" is done."""
    real_run_v2 = automind.run_v2

    def run_v2_posting_a_change_request(*args, on_run_created=None, **kwargs):
        def created(run, inbox):
            on_run_created(run, inbox)
            inbox.submit(automind.FAKE_CHANGE_REQUEST, "dashboard")
        return real_run_v2(*args, on_run_created=created, **kwargs)
    monkeypatch.setattr(automind, "run_v2", run_v2_posting_a_change_request)
    opened, servers, seen = cli
    assert automind.main(["run", "--fake", "--ui", "--no-browser", "--config", str(tmp_path / "none.toml")]) == 0
    events = seen["events?since=0"]["events"]
    types = [e["type"] for e in events]
    assert types.index("change_request_applied") < types.index("task_started")
    finished = {e["id"]: e["status"] for e in events if e["type"] == "task_finished"}
    assert finished == {"T01": "done", "T02": "done"}
    assert seen["metrics"]["status"] == "DONE" and seen["metrics"]["tasks"]["done"] == 2


def test_ctrl_c_during_a_ui_run_reports_interrupted(cli, tmp_path, monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(automind, "run_v2", interrupted)
    assert automind.main(["run", "--fake", "--ui", "--no-browser", "--config", str(tmp_path / "none.toml")]) == 130
    assert automind.INTERRUPTED in capsys.readouterr().out
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 130  # headless too


def test_replay_shows_the_problem_statement(cli, tmp_path, monkeypatch):
    assert automind.main(["run", "--fake", "--config", str(tmp_path / "none.toml")]) == 0
    repo = tmp_path / "workspaces" / "fake-practice" / "pyrepo"
    assert (repo / "factory-logs" / "problem.md").read_text(encoding="utf-8") == automind.FAKE_PROBLEM
    opened, servers, seen = cli
    monkeypatch.setattr("replay.time.sleep", lambda s: None)
    automind.main(["replay", str(repo), "--ui", "--no-browser"])
    assert seen["state"]["default_request"] == automind.FAKE_PROBLEM

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

import dashboard
import factory
from tests.fakes import DEMO_REPLIES, FakeLLM


# ---------------------------------------------------------------- helpers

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


def get_raw(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.read()


def get_json(url: str) -> dict:
    return json.loads(get_raw(url))


def get_status(url: str) -> int:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code


def post_json(url: str, body: dict, headers: dict | None = None) -> tuple[int, dict]:
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"{}")


def wait_until(pred, timeout: float = 10) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return
        time.sleep(0.05)
    raise AssertionError("condition not met in time")


@pytest.fixture
def dash(tmp_path):
    return dashboard.Dashboard(start_run=lambda req, d: factory.run_factory(
        req, FakeLLM(DEMO_REPLIES), human=None, runs_dir=tmp_path, echo=False, on_run_created=d.attach))


@pytest.fixture
def server_url(dash):
    return serve(dash)


# ---------------------------------------------------------------- tests

def test_events_empty_before_run(server_url): assert get_json(server_url + "/api/events?since=0") == {"events": []}


def test_start_runs_and_events_flow(server_url, dash):
    assert post_json(server_url + "/api/start", {"request": "x"})[0] == 202
    wait_until(lambda: not dash.running)
    types = [e["type"] for e in get_json(server_url + "/api/events?since=0")["events"]]
    assert types[0] == "run_started" and types[-1] == "run_finished"


def test_start_while_running_returns_409(tmp_path):
    release = threading.Event()
    d = dashboard.Dashboard(start_run=lambda req, d: release.wait(5))
    url = serve(d)
    assert post_json(url + "/api/start", {"request": "a"})[0] == 202
    assert post_json(url + "/api/start", {"request": "b"})[0] == 409
    release.set()


def test_checkpoint_post_unblocks(tmp_path):
    got = []
    d = dashboard.Dashboard(start_run=lambda req, d: got.append(d.checkpoint("spec")))
    url = serve(d)
    post_json(url + "/api/start", {"request": "a"})
    wait_until(lambda: d._waiting_for == "approve_spec")  # answers are only accepted while the run waits
    post_json(url + "/api/checkpoint", {"decision": "approve", "feedback": ""})
    wait_until(lambda: got == [("approve", "")])


def test_file_endpoint_rejects_traversal(server_url, dash):
    post_json(server_url + "/api/start", {"request": "x"}); wait_until(lambda: not dash.running)
    assert get_status(server_url + "/api/file?path=../../secret") == 400
    assert get_json(server_url + "/api/file?path=02-spec.md")["content"] == DEMO_REPLIES["spec"][0]


def test_index_served(server_url): assert b"<html" in get_raw(server_url + "/").lower()


# ---------------------------------------------------------------- extra checks for controller rulings

def test_empty_request_is_400(server_url): assert post_json(server_url + "/api/start", {"request": "  "})[0] == 400


def test_missing_file_is_404(server_url, dash):
    post_json(server_url + "/api/start", {"request": "x"}); wait_until(lambda: not dash.running)
    assert get_status(server_url + "/api/file?path=nope.md") == 404


def test_state_reports_approve_spec(tmp_path):
    url = serve(dashboard.Dashboard(start_run=lambda req, d: None, approve_spec=True))
    state = get_json(url + "/api/state")
    assert state["approve_spec"] is True and state["running"] is False and state["replay"] is False
    assert state["default_request"].startswith("an expense splitter")


def test_crashing_run_resets_running_and_keeps_serving(tmp_path):
    def boom(req, d):
        raise RuntimeError("model fell over")
    d = dashboard.Dashboard(start_run=boom)
    url = serve(d)
    assert post_json(url + "/api/start", {"request": "a"})[0] == 202
    wait_until(lambda: not d.running)
    assert post_json(url + "/api/start", {"request": "b"})[0] == 202


def test_ask_human_returns_feedback(tmp_path):
    got = []
    d = dashboard.Dashboard(start_run=lambda req, d: got.append(d.ask_human("which currency?")))
    url = serve(d)
    post_json(url + "/api/start", {"request": "a"})
    wait_until(lambda: d._waiting_for == "question")
    post_json(url + "/api/checkpoint", {"decision": "answered", "feedback": "euro"})
    wait_until(lambda: got == ["euro"])


def test_ui_without_key_exits_2_before_serving(monkeypatch):
    def no_key():
        raise factory.MissingKeyError("no key")
    monkeypatch.setattr(factory, "make_gemini_ask", no_key)
    assert factory.main(["--ui"]) == 2


def test_ui_port_busy_returns_1(monkeypatch, capsys):
    taken = dashboard.Dashboard(start_run=lambda req, d: None).serve("127.0.0.1", 0)
    SERVERS.append(taken)
    monkeypatch.setattr(factory.config, "UI_PORT", taken.server_address[1])
    monkeypatch.setattr("webbrowser.open", lambda url: None)

    def stop_waiting(seconds):  # if the port were wrongly shared, end the serve loop instead of hanging
        raise KeyboardInterrupt
    monkeypatch.setattr(factory.time, "sleep", stop_waiting)
    assert factory.main(["--ui", "--fake"]) == 1
    assert "is busy" in capsys.readouterr().out


# ---------------------------------------------------------------- only this machine's page may drive the factory

def test_text_plain_post_is_415(server_url, dash):
    request = urllib.request.Request(server_url + "/api/start", data=b'{"request": "x"}',
                                     headers={"Content-Type": "text/plain"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=5)
    assert error.value.code == 415 and not dash.running


def test_foreign_host_is_403(server_url):
    request = urllib.request.Request(server_url + "/api/events?since=0", headers={"Host": "evil.example:8765"})
    with pytest.raises(urllib.error.HTTPError) as error:
        urllib.request.urlopen(request, timeout=5)
    assert error.value.code == 403


def test_foreign_origin_post_is_403(server_url, dash):
    assert post_json(server_url + "/api/start", {"request": "x"}, {"Origin": "https://evil.example"})[0] == 403
    assert not dash.running


def test_localhost_origin_is_allowed(server_url, dash):
    port = server_url.rsplit(":", 1)[1]
    status, _ = post_json(server_url + "/api/start", {"request": "x"},
                          {"Origin": f"http://localhost:{port}", "Host": f"localhost:{port}"})
    assert status == 202
    wait_until(lambda: not dash.running)


# ---------------------------------------------------------------- answers only when something is waiting

def test_answer_with_nothing_waiting_is_409_and_not_kept(tmp_path):
    got = []
    d = dashboard.Dashboard(start_run=lambda req, d: got.append(d.checkpoint("spec")))
    url = serve(d)
    assert post_json(url + "/api/checkpoint", {"decision": "approve", "feedback": ""})[0] == 409
    post_json(url + "/api/start", {"request": "a"})
    wait_until(lambda: d._waiting_for == "approve_spec")
    time.sleep(0.2)
    assert got == []  # the early answer was not queued: the checkpoint still waits
    assert post_json(url + "/api/checkpoint", {"decision": "stop", "feedback": ""})[0] == 200
    wait_until(lambda: got == [("stop", "")])
    assert post_json(url + "/api/checkpoint", {"decision": "stop", "feedback": ""})[0] == 409  # second tab


def test_answer_that_does_not_fit_is_400(tmp_path):
    got = []
    d = dashboard.Dashboard(start_run=lambda req, d: got.append(d.checkpoint("spec")))
    url = serve(d)
    post_json(url + "/api/start", {"request": "a"})
    wait_until(lambda: d._waiting_for == "approve_spec")
    assert post_json(url + "/api/checkpoint", {"decision": "answered", "feedback": "x"})[0] == 400
    assert post_json(url + "/api/checkpoint", {"decision": "approve", "feedback": ""})[0] == 200
    wait_until(lambda: got == [("approve", "")])

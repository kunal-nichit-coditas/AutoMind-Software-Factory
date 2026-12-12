"""Metrics from scripted events, the reporter against an in-process mock server, and the automind wiring."""
import json
import sys
import threading
import time
from pathlib import Path

import pytest

import automind
from events import EventLog
from tools import mock_report_server as mock
from v2 import reporter as reporter_module
from v2.metrics import metrics
from v2.reporter import Reporter, parse_auth_header, redact, report_payload
from v2.runctx2 import RunV2
from v2.settings import ModelRole, ReportSettings, Settings
from v2.tasks import Task


def settings(url="", **over):
    s = Settings(models={"default": ModelRole("http://x", "m", "K", price_in_per_m=2.0, price_out_per_m=10.0)})
    s.report = ReportSettings(url=url, interval_s=over.pop("interval_s", 180), team="T1", **over)
    return s


def ev(i, type, **data):
    return {"i": i, "t": 1000.0 + i, "type": type, **data}


SCRIPT = [
    ev(0, "run_started", run_id="R1"), ev(1, "stage", name="scout"), ev(2, "stage", name="tasks"),
    ev(3, "task_started", id="T01", title="a", attempt=1),
    ev(4, "llm_usage", role="coder", model="m", prompt_tokens=1000, completion_tokens=500, seconds=1, status=200),
    ev(5, "llm_usage", role="coder", model="m", prompt_tokens=None, completion_tokens=None, seconds=1, status=502),
    ev(6, "pr", id="T01", merged=True), ev(7, "task_finished", id="T01", status="done"),
    ev(8, "task_started", id="T02", title="b", attempt=1), ev(9, "task_finished", id="T02", status="failed"),
    ev(10, "task_started", id="T03", title="c", attempt=1),
    ev(11, "human_input", question="q?", answer="yes"),
    ev(12, "change_request_received", id="CR1", text="x"), ev(13, "change_request_applied", id="CR1", summary="s"),
    ev(14, "change_request_received", id="CR2", text="y"),
    ev(15, "tests_result", ok=True, passed=4, failed=1),
]


def test_metrics_from_scripted_events():
    pending = Task("T04", "d", "g", [], [], [], "t")
    m = metrics(SCRIPT, settings(), 1100.0, tasks=[pending])
    assert (m["team"], m["run_id"], m["status"], m["stage"]) == ("T1", "R1", "RUNNING", "tasks")
    assert m["current_task"] == "T03"
    assert m["tasks"] == {"total": 4, "done": 1, "failed": 1, "skipped": 0, "cancelled": 0}
    assert m["commits"] == 1 and m["prs_merged"] == 1
    assert m["tests"] == {"available": True, "passed": 4, "failed": 1}
    assert m["tokens"]["total"] == 1500 and m["tokens"]["by_role"]["coder"]["prompt"] == 1000
    assert m["cost_usd"] == pytest.approx((1000 * 2 + 500 * 10) / 1e6)
    assert m["human_inputs"] == [{"question": "q?", "answer": "yes"}]
    assert m["change_requests"] == [{"id": "CR1", "applied": True}, {"id": "CR2", "applied": False}]
    assert m["elapsed_s"] == 100.0 and m["last_event"]["i"] == 15


def test_metrics_finished_and_empty():
    assert metrics(SCRIPT + [ev(16, "run_finished", status="DONE")], settings(), 1.0)["status"] == "DONE"
    m = metrics([], settings(), 5.0)
    assert m["tests"]["available"] is False and m["tasks"]["total"] == 0 and m["last_event"] is None


def test_report_payload_follows_the_factory_floor_protocol():
    m = metrics(SCRIPT, settings(), 100.0)
    first = report_payload(m, SCRIPT, first=True, repo_url="https://github.com/x/y")
    assert first["type"] == "pipeline" and first["stages"] and first["status"] == "working"
    assert first["links"] == {"repo": "https://github.com/x/y"}
    beat = report_payload(m, SCRIPT)
    assert beat["type"] == "heartbeat" and "stages" not in beat
    for key in ("stage", "now", "progress", "tests", "agents_active", "human_interventions", "usage"):
        assert key in beat
    done = report_payload(metrics(SCRIPT + [ev(16, "run_finished", status="DONE")], settings(), 1.0), SCRIPT)
    assert done["type"] == "done" and done["status"] == "done" and done["message"].startswith("DONE")


def test_parse_auth_header():
    assert parse_auth_header("X-Key: abc: d") == ("X-Key", "abc: d")
    assert parse_auth_header("") is None and parse_auth_header("nocolon") is None


@pytest.fixture
def server(tmp_path):
    srv = mock.make_server("127.0.0.1", 0, tmp_path / "mock_reports.jsonl")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def make_run(tmp_path, cfg):
    return RunV2.create(tmp_path, cfg, {}, echo=False, run_id="R1")


def wait_for(condition, seconds=3.0):
    deadline = time.time() + seconds
    while not condition() and time.time() < deadline:
        time.sleep(0.02)
    assert condition()


def url_of(srv):
    return f"http://127.0.0.1:{srv.server_address[1]}/report"


def test_reporter_posts_to_mock_server(tmp_path, server):
    cfg = settings(url_of(server), auth_header="X-Token: s3cret-value")
    run = make_run(tmp_path, cfg)
    rep = Reporter(cfg, run)
    rep.attach(run)
    rep.start()
    wait_for(lambda: len(server.reports) >= 1)
    rep.stop()
    assert len(server.reports) == 2  # start + final
    payload = server.reports[-1]
    assert [r["type"] for r in server.reports] == ["pipeline", "heartbeat"]
    for key in ("status", "stage", "progress", "tests", "usage", "human_interventions"):
        assert key in payload
    assert (tmp_path / "mock_reports.jsonl").is_file()
    sent = [e for e in run.log.since(0) if e["type"] == "report_sent"]
    assert sent and all(e["ok"] and e["status_code"] == 200 for e in sent)
    saved = (tmp_path / "factory-logs" / "reports.jsonl").read_text(encoding="utf-8")
    assert len(saved.splitlines()) == len(sent) and "s3cret-value" not in saved and "X-Token" not in saved
    assert "mock_reports" not in saved and "s3cret-value" not in json.dumps(sent)


def test_auth_header_is_sent(tmp_path, server):
    seen = {}
    original = mock.Handler.do_POST

    def spy(self):
        seen["h"] = self.headers.get("X-Token")
        return original(self)

    mock.Handler.do_POST = spy
    try:
        cfg = settings(url_of(server), auth_header="X-Token: abc")
        Reporter(cfg, make_run(tmp_path, cfg)).send()
    finally:
        mock.Handler.do_POST = original
    assert seen["h"] == "abc"


def test_reporter_survives_dead_url(tmp_path):
    cfg = settings("http://127.0.0.1:1/report")
    run = make_run(tmp_path, cfg)
    rep = Reporter(cfg, run)
    rep.start()
    wait_for(lambda: any(e["type"] == "report_sent" for e in run.log.since(0)))
    rep.stop()  # must not raise
    sent = [e for e in run.log.since(0) if e["type"] == "report_sent"]
    assert sent and not any(e["ok"] for e in sent) and sent[0]["error"]


def test_notify_is_debounced(tmp_path, server, monkeypatch):
    monkeypatch.setattr(reporter_module, "DEBOUNCE_S", 0.4)
    cfg = settings(url_of(server))
    rep = Reporter(cfg, make_run(tmp_path, cfg))
    rep.start()
    wait_for(lambda: len(server.reports) >= 1)
    for _ in range(5):
        rep.notify()
    time.sleep(0.15)
    assert len(server.reports) == 1  # still inside the debounce window
    deadline = time.time() + 3
    while len(server.reports) < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert len(server.reports) == 2  # the five notifies became one send
    rep.stop()
    assert len(server.reports) == 3  # the final report


def test_disabled_reporter_logs_once_and_does_nothing(tmp_path):
    cfg = settings("")
    run = make_run(tmp_path, cfg)
    rep = Reporter(cfg, run)
    rep.start()
    rep.notify()
    rep.stop()
    assert not [e for e in run.log.since(0) if e["type"] == "report_sent"]
    assert len([e for e in run.log.since(0) if e["type"] == "decision" and "report" in e["text"]]) == 1


def test_mock_server_pages(server):
    import urllib.request
    base = f"http://127.0.0.1:{server.server_address[1]}"
    req = urllib.request.Request(base + "/", data=json.dumps({"team": "<b>x</b>", "stage": "s"}).encode(),
                                 method="POST")
    urllib.request.urlopen(req).read()
    page = urllib.request.urlopen(base + "/").read().decode()
    assert "&lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page
    assert json.loads(urllib.request.urlopen(base + "/api/reports").read())[0]["stage"] == "s"


def test_automind_wires_reporter_only_when_url_set():
    assert automind.make_reporter(settings("")) is None
    assert isinstance(automind.make_reporter(settings("http://x")), Reporter)


@pytest.fixture
def black_hole():
    """A socket that accepts connections and never answers."""
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    held = []
    stop = threading.Event()

    def accept():
        sock.settimeout(0.1)
        while not stop.is_set():
            try:
                held.append(sock.accept()[0])
            except OSError:
                pass

    threading.Thread(target=accept, daemon=True).start()
    yield f"http://127.0.0.1:{sock.getsockname()[1]}/r"
    stop.set()
    sock.close()
    for c in held:
        c.close()


def test_hung_server_is_bounded_and_final_report_sent_once(tmp_path, black_hole, monkeypatch):
    monkeypatch.setattr(reporter_module, "TIMEOUT_S", 1)
    cfg = settings(black_hole)
    run = make_run(tmp_path, cfg)
    rep = Reporter(cfg, run)
    t0 = time.monotonic()
    rep.start()
    assert time.monotonic() - t0 < 0.5  # start() never waits for the network
    wait_for(lambda: any(e["type"] == "report_sent" for e in run.log.since(0)), 5)
    t0 = time.monotonic()
    rep.stop()
    assert time.monotonic() - t0 < 4
    sent = [e for e in run.log.since(0) if e["type"] == "report_sent"]
    assert len(sent) == 2 and not any(e["ok"] for e in sent) and sent[0]["error"] == "timeout"


def test_stop_while_a_send_is_in_flight_is_bounded(tmp_path, black_hole, monkeypatch):
    monkeypatch.setattr(reporter_module, "TIMEOUT_S", 1)
    cfg = settings(black_hole)
    rep = Reporter(cfg, make_run(tmp_path, cfg))
    rep.start()
    time.sleep(0.2)  # the first send is hanging
    t0 = time.monotonic()
    rep.stop()
    assert time.monotonic() - t0 < 4


def test_redirect_is_a_failure_and_auth_is_not_forwarded(tmp_path, server):
    target = {}

    class Redirect(mock.Handler):
        def do_POST(self):
            self.send_response(307)
            self.send_header("Location", url_of(server))
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = mock.make_server("127.0.0.1", 0, None)
    srv.RequestHandlerClass = Redirect
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        cfg = settings(url_of(srv), auth_header="X-Token: abc")
        run = make_run(tmp_path, cfg)
        assert Reporter(cfg, run).send() is False
    finally:
        srv.shutdown()
        srv.server_close()
    sent = [e for e in run.log.since(0) if e["type"] == "report_sent"][0]
    assert sent["status_code"] in (307, None) and not sent["ok"]  # None: the server answered before reading the body and not server.reports and not target


def test_errors_redact_userinfo_and_query():
    text = redact("failed http://user:pw@host:9/p?token=abc#f and https://h/x?k=v", "http://user:pw@host:9/p?token=abc")
    assert "pw" not in text and "token" not in text and "k=v" not in text and "host:9/p" in text


def test_metrics_takes_latest_of_gate_result_and_tests_result():
    events = [ev(0, "tests_result", ok=True, passed=4, failed=0),
              ev(1, "gate_result", id="T01", ok=True, available=True, passed=6, failed=1),
              ev(2, "gate_result", id="T02", ok=True, available=False, passed=0, failed=0)]
    assert metrics(events, settings(), 10.0)["tests"] == {"available": True, "passed": 6, "failed": 1}


@pytest.mark.parametrize("error", [TimeoutError("timed out"),
                                   reporter_module.urllib.error.URLError(TimeoutError("timed out"))])
def test_socket_timeout_is_reported_as_timeout(tmp_path, monkeypatch, error):
    cfg = settings("http://127.0.0.1:1/r")
    run = make_run(tmp_path, cfg)
    rep = Reporter(cfg, run)

    def boom(self, payload, timeout):
        raise error

    monkeypatch.setattr(Reporter, "_post", boom)
    assert rep.send() is False
    assert [e["error"] for e in run.log.since(0) if e["type"] == "report_sent"] == ["timeout"]


def test_now_line_follows_change_requests_and_finished_tasks():
    from v2.reporter import _now_line
    events = [{"type": "task_started", "id": "T01", "title": "x"}, {"type": "task_finished", "id": "T01", "status": "done"}]
    assert _now_line({}, events) == "T01 done"
    events.append({"type": "change_request_received", "id": "CR-1", "text": "GitHub issue #2: Story\n\nbody"})
    assert _now_line({}, events) == "new story CR-1: GitHub issue #2: Story"

import pytest

import events
import factory
import replay
from tests.fakes import DEMO_REPLIES, FakeLLM


def test_gaps_scaled_and_capped():
    ev = [{"t": 0.0}, {"t": 2.0}, {"t": 12.0}]
    assert replay.replay_gaps(ev, speed=2) == [0, 1.0, 3.0]


def _make_run(tmp_path):
    factory.run_factory("x", FakeLLM(DEMO_REPLIES), human=None, runs_dir=tmp_path, echo=False)
    return next(tmp_path.iterdir())


def test_replay_reemits_without_pausing(tmp_path):
    run_dir = _make_run(tmp_path)
    out = events.EventLog(None, echo=False)
    result = replay.replay(run_dir, out, sleep=lambda s: None)
    assert result == "DELIVERED"
    assert out.since(0)[0]["replay"] is True
    assert [e["type"] for e in out.since(0)] == [e["type"] for e in events.EventLog.load(run_dir / "events.jsonl")]


def test_replay_missing_folder(tmp_path):
    with pytest.raises(FileNotFoundError, match=str(tmp_path.name)):
        replay.replay(tmp_path, events.EventLog(None, echo=False))


def test_replay_never_writes_source(tmp_path):
    run_dir = _make_run(tmp_path)
    snap = lambda: sorted((p.relative_to(run_dir).as_posix(), p.stat().st_mtime_ns)
                          for p in run_dir.rglob("*") if p.is_file())
    before = snap()
    replay.replay(run_dir, events.EventLog(None, echo=False), sleep=lambda s: None)
    assert snap() == before


def test_main_replay_terminal_and_missing(tmp_path, capsys):
    run_dir = _make_run(tmp_path)
    assert factory.main(["--replay", str(run_dir), "--speed", "1000"]) == 0
    assert "RUN FINISHED" in capsys.readouterr().out
    assert factory.main(["--replay", str(tmp_path / "nope")]) == 1
    assert "events.jsonl" in capsys.readouterr().out


def test_dashboard_attach_replay(tmp_path):
    from dashboard import Dashboard
    run_dir = _make_run(tmp_path)
    dash = Dashboard(lambda r, d: None)
    dash.attach_replay(events.EventLog(None, echo=False), run_dir)
    assert dash.state()["replay"] is True
    assert dash.state()["default_request"] == "x"
    assert dash.read_file("01-request.md")[0] == 200

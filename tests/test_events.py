import events


def test_emit_appends_jsonl_with_index(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl", echo=False)
    log.emit("run_started", request="r", run_id="id", replay=False)
    log.emit("decision", text="hello")
    loaded = events.EventLog.load(tmp_path / "events.jsonl")
    assert [e["i"] for e in loaded] == [0, 1]
    assert loaded[1]["type"] == "decision" and loaded[1]["text"] == "hello"


def test_since_returns_tail():
    log = events.EventLog(None, echo=False)
    for k in range(3):
        log.emit("decision", text=str(k))
    assert [e["text"] for e in log.since(1)] == ["1", "2"]


def test_format_event_covers_all_types():
    for e in [{"type": "station_started", "station": "code", "attempt": 2},
              {"type": "decision", "text": "x"}, {"type": "run_finished", "status": "DELIVERED"}]:
        assert isinstance(events.format_event(e), str) and events.format_event(e)


def test_format_event_every_listed_type():
    samples = [
        {"type": "run_started", "request": "todo app", "run_id": "id", "replay": False},
        {"type": "run_started", "request": "todo app", "run_id": "id", "replay": True},
        {"type": "station_started", "station": "spec", "attempt": 1},
        {"type": "llm_call", "station": "spec", "file": "01-spec.md"},
        {"type": "files_written", "station": "code", "written": ["a.py"], "refused": ["../x"]},
        {"type": "tests_result", "attempt": 2, "ok": False, "passed": 3, "failed": 2, "file": "t.txt"},
        {"type": "tests_result", "attempt": 1, "ok": True, "passed": 5, "failed": 0, "file": "t.txt"},
        {"type": "decision", "text": "x"},
        {"type": "checkpoint_waiting", "kind": "question", "question": "Which?", "file": "q.md"},
        {"type": "checkpoint_waiting", "kind": "approve_spec", "question": "", "file": "s.md"},
        {"type": "checkpoint_answered", "kind": "question", "decision": "answered", "feedback": "yes"},
        {"type": "checkpoint_answered", "kind": "approve_spec", "decision": "stop", "feedback": ""},
        {"type": "station_finished", "station": "test", "status": "passed"},
        {"type": "station_finished", "station": "test", "status": "failed"},
        {"type": "run_finished", "status": "DELIVERED"},
        {"type": "mystery"},
    ]
    for e in samples:
        line = events.format_event(e)
        assert line and "\n" not in line, e
    assert events.format_event(samples[2]) == "▶ SPEC (attempt 1)"
    assert events.format_event(samples[-1]) == "· mystery"


def test_terminal_print_survives_unicode(monkeypatch):
    import io
    import sys
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    events.print_event({"type": "decision", "text": "owes ₹ 🎉"})
    sys.stdout.flush()
    assert b"owes" in raw.getvalue()


def test_format_tests_result_without_counts():
    timed_out = {"type": "tests_result", "ok": False, "passed": 0, "failed": 0, "timed_out": True}
    none_ran = {"type": "tests_result", "ok": False, "passed": 0, "failed": 0}
    assert events.format_event(timed_out) == "  ⚖ tests timed out"
    assert events.format_event(none_ran) == "  ⚖ no tests ran"

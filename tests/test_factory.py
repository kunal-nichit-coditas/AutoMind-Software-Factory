import config
import events
import factory
from tests.fakes import BAD, GOOD, FakeLLM


def never_ask(question):
    raise AssertionError("factory asked a human without being blocked")


def run_with(tmp_path, replies, human=never_ask, approve_spec=None):
    status = factory.run_factory("expense splitter", FakeLLM(replies), human=human, approve_spec=approve_spec,
                                 runs_dir=tmp_path, echo=False)
    run_dir = next(tmp_path.iterdir())
    return status, run_dir, events.EventLog.load(run_dir / "events.jsonl")


BASE = {"spec": ["spec"], "plan": ["plan"], "package": ["# readme"]}


def test_happy_path_delivered(tmp_path):
    status, run_dir, ev = run_with(tmp_path, {**BASE, "code": [GOOD], "review": ["VERDICT: APPROVE"]})
    assert status == "DELIVERED" and ev[-1] == {**ev[-1], "type": "run_finished", "status": "DELIVERED"}
    assert any((run_dir / "dist").glob("*.zip")) and (run_dir / "factory-log.md").exists()


def test_test_gate_loops_back_then_passes(tmp_path):
    status, _, ev = run_with(tmp_path, {**BASE, "code": [BAD, GOOD], "review": ["VERDICT: APPROVE"]})
    assert status == "DELIVERED"
    assert any(e["type"] == "decision" and "attempt 2 of 3" in e["text"] for e in ev)


def test_three_failures_stop_with_failed_tests(tmp_path):
    status, run_dir, ev = run_with(tmp_path, {**BASE, "code": [BAD, BAD, BAD]})
    assert status == "FAILED_TESTS" and not (run_dir / "dist").exists()
    assert ev[-1]["type"] == "run_finished" and ev[-1]["status"] == "FAILED_TESTS"


def test_review_rework_then_approve(tmp_path):
    status, _, _ = run_with(tmp_path, {**BASE, "code": [GOOD, GOOD], "review": ["VERDICT: CHANGES_REQUESTED", "VERDICT: APPROVE"]})
    assert status == "DELIVERED"


def test_rework_breaks_tests_restores_last_passing(tmp_path):
    status, run_dir, ev = run_with(tmp_path, {**BASE, "code": [GOOD, BAD, BAD, BAD], "review": ["VERDICT: CHANGES_REQUESTED"]})
    assert status == "DELIVERED_WITH_REVIEW_NOTES"
    assert ev[-1]["type"] == "run_finished" and ev[-1]["status"] == "DELIVERED_WITH_REVIEW_NOTES"
    assert any(e["type"] == "decision" and e["text"] == "rework broke the tests → restored last passing version" for e in ev)
    assert "return a + b" in (run_dir / "app" / "main.py").read_text(encoding="utf-8")


def test_second_changes_requested_still_delivers_with_notes(tmp_path):
    status, _, _ = run_with(tmp_path, {**BASE, "code": [GOOD, GOOD], "review": ["VERDICT: CHANGES_REQUESTED"] * 2})
    assert status == "DELIVERED_WITH_REVIEW_NOTES"


def test_no_human_pause_by_default(tmp_path):
    status, _, ev = run_with(tmp_path, {**BASE, "code": [GOOD], "review": ["VERDICT: APPROVE"]})  # never_ask would raise
    assert status == "DELIVERED" and not any(e["type"] == "checkpoint_waiting" for e in ev)


def test_blocker_asks_human_once_then_continues(tmp_path):
    asked = []
    status, _, ev = run_with(tmp_path, {**BASE, "spec": ["BLOCKER: Which game?", "spec"], "code": [GOOD],
                                        "review": ["VERDICT: APPROVE"]},
                             human=lambda q: asked.append(q) or "tic tac toe")
    assert status == "DELIVERED" and asked == ["Which game?"]
    assert [e["feedback"] for e in ev if e["type"] == "checkpoint_answered"] == ["tic tac toe"]


def test_blocker_without_human_makes_assumption(tmp_path):
    fake = FakeLLM({**BASE, "spec": ["BLOCKER: Which game?", "spec"], "code": [GOOD], "review": ["VERDICT: APPROVE"]})
    status = factory.run_factory("make something", fake, human=None, runs_dir=tmp_path, echo=False)
    assert status == "DELIVERED"
    assert factory.NO_HUMAN_FEEDBACK in [p for s, p in fake.calls if s == "spec"][1]


def test_blocker_twice_without_human_ends_blocked(tmp_path):
    status, _, _ = run_with(tmp_path, {"spec": ["BLOCKER: a?", "BLOCKER: b?"]}, human=None)
    assert status == "BLOCKED"


def test_opt_in_approval_stop(tmp_path):
    status, _, _ = run_with(tmp_path, {"spec": ["spec"]}, approve_spec=lambda s: ("stop", ""))
    assert status == "STOPPED_BY_USER"


def test_opt_in_approval_edit_reruns_spec(tmp_path):
    answers = iter([("edit", "add currency"), ("approve", "")])
    status, _, ev = run_with(tmp_path, {**BASE, "spec": ["v1", "v2"], "code": [GOOD], "review": ["VERDICT: APPROVE"]},
                             approve_spec=lambda s: next(answers))
    assert status == "DELIVERED"
    assert [e["decision"] for e in ev if e["type"] == "checkpoint_answered"] == ["edit", "approve"]


def test_main_without_key_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(config, "get_api_key", lambda *a, **k: None)
    assert factory.main(["hello"]) == 2
    assert ".env" in capsys.readouterr().out


def test_main_fake_runs_end_to_end(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(factory, "FAKE_DELAY_SECONDS", 0)
    assert factory.main(["--fake", "--auto", "demo"]) == 0
    assert any((next(tmp_path.iterdir()) / "dist").glob("*.zip"))


def test_rework_passes_review_text_to_coder_and_keeps_tests(tmp_path):
    fake = FakeLLM({**BASE, "code": [GOOD, GOOD], "review": ["Rename things.\nVERDICT: CHANGES_REQUESTED", "VERDICT: APPROVE"]})
    status = factory.run_factory("expense splitter", fake, human=None, runs_dir=tmp_path, echo=False)
    run_dir = next(tmp_path.iterdir())
    code_prompts = [p for s, p in fake.calls if s == "code"]
    assert status == "DELIVERED" and "Rename things." in code_prompts[1] and "all tests currently pass" in code_prompts[1]
    assert (run_dir / "app" / "test_main.py").read_text(encoding="utf-8") == GOOD.split("=== FILE: test_main.py ===\n")[1]


def test_crash_is_logged_then_reraised(tmp_path):
    import pytest
    with pytest.raises(AssertionError):
        factory.run_factory("x", FakeLLM({"spec": ["spec"]}), human=None, runs_dir=tmp_path, echo=False)
    run_dir = next(tmp_path.iterdir())
    ev = events.EventLog.load(run_dir / "events.jsonl")
    assert ev[-1]["type"] == "run_finished" and ev[-1]["status"] == "CRASHED"
    assert "run crashed: AssertionError" in ev[-2]["text"] and (run_dir / "factory-log.md").exists()


def test_two_answers_then_forced_assumption(tmp_path):
    asked = []
    replies = {**BASE, "spec": ["BLOCKER: a?", "BLOCKER: b?", "BLOCKER: c?", "spec"], "code": [GOOD], "review": ["VERDICT: APPROVE"]}
    status, _, ev = run_with(tmp_path, replies, human=lambda q: asked.append(q) or "ans")
    assert status == "DELIVERED" and asked == ["a?", "b?"]
    attempts = [e["attempt"] for e in ev if e["type"] == "station_started" and e["station"] == "spec"]
    assert attempts == sorted(set(attempts))


def test_no_files_on_first_attempt_can_still_add_tests(tmp_path):
    status, run_dir, _ = run_with(tmp_path, {**BASE, "code": ["Sorry, here you go:", GOOD], "review": ["VERDICT: APPROVE"]})
    assert status == "DELIVERED"
    assert (run_dir / "app" / "test_main.py").exists()


def test_factory_log_has_times_and_station_durations(tmp_path):
    import re
    _, run_dir, _ = run_with(tmp_path, {**BASE, "code": [GOOD], "review": ["VERDICT: APPROVE"]})
    lines = (run_dir / "factory-log.md").read_text(encoding="utf-8").split("\n\nFinal status")[0].splitlines()
    assert lines and all(re.match(r"\d\d:\d\d:\d\d ", line) for line in lines)
    finished = [line for line in lines if "SPEC passed" in line]
    assert len(finished) == 1 and re.search(r"\(took \d+(\.\d)?s\)$", finished[0])


def test_no_tests_ran_is_named_plainly(tmp_path):
    no_tests = "=== FILE: main.py ===\nx = 1\n"
    _, _, ev = run_with(tmp_path, {**BASE, "code": [no_tests, GOOD], "review": ["VERDICT: APPROVE"]})
    texts = [e["text"] for e in ev if e["type"] == "decision"]
    assert "no tests ran → back to coder, attempt 2 of 3" in texts
    assert not any("0/0" in t for t in texts)


def test_speed_must_be_positive(capsys):
    import pytest
    with pytest.raises(SystemExit):
        factory.main(["--replay", "demo-runs/expense-splitter", "--speed", "0"])
    assert "--speed" in capsys.readouterr().err

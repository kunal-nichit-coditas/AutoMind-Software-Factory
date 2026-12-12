import json

import pytest

from events import format_event
from llm import MAX_RETRIES, RateLimited
from v2.runctx2 import RunV2
from v2.settings import Settings


def make(tmp_path, asks=None, human=None, **kw):
    return RunV2.create(tmp_path, Settings(), asks or {"coder": lambda s, sy, p: "reply"}, human=human, echo=False, **kw)


def test_create_makes_folders_and_event(tmp_path):
    run = make(tmp_path, run_id="X1")
    for d in ("llm-calls", "inbox", "changes"):
        assert (tmp_path / "factory-logs" / d).is_dir()
    assert not (tmp_path / "factory-logs" / ".gitignore").exists()
    ev = json.loads((tmp_path / "factory-logs" / "events.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert (ev["type"], ev["mode"], ev["run_id"]) == ("run_started", "v2", "X1")
    assert run.integration_branch == "automind/run-X1"


def test_call_saves_transcript_and_unknown_role(tmp_path):
    run = make(tmp_path)
    assert run.call("coder", "scout", "sys", "prm") == "reply"
    text = (tmp_path / "factory-logs/llm-calls/01-scout.md").read_text(encoding="utf-8")
    assert "sys" in text and "prm" in text and "reply" in text
    with pytest.raises(KeyError, match="reviewer"):
        run.call("reviewer", "x", "s", "p")


def test_rate_limit_retries_visibly(tmp_path):
    calls = []

    def ask(station, system, prompt):
        calls.append(1)
        if len(calls) < 3:
            raise RateLimited("429")
        return "ok"

    run = make(tmp_path, asks={"coder": ask})
    waits = []
    run.sleep = waits.append
    assert run.call("coder", "s", "a", "b") == "ok"
    assert len(waits) == 2
    events = run.log.since(0)
    texts = [e["text"] for e in events if e["type"] == "decision"]
    assert texts[0].startswith("rate limited (coder) → waiting") and f"retry 1/{MAX_RETRIES}" in texts[0]


def test_save_and_escape(tmp_path):
    run = make(tmp_path)
    assert run.save("plan/a.md", "hi") == "plan/a.md"
    assert (tmp_path / "factory-logs/plan/a.md").read_text(encoding="utf-8") == "hi"
    with pytest.raises(ValueError):
        run.save("../evil.txt", "x")


def test_ask_human(tmp_path):
    assert make(tmp_path).ask_human("q?") is None
    run = make(tmp_path / "b" if False else tmp_path, human=lambda q: "yes")
    assert run.ask_human("q?") == "yes"
    assert run.log.since(0)[-1]["type"] == "human_input"


def test_no_human_decision(tmp_path):
    run = make(tmp_path)
    run.ask_human("q?")
    assert "no human available" in run.log.since(0)[-1]["text"]


def test_deadline(tmp_path):
    run = make(tmp_path)
    now = [run.started]
    run.clock = lambda: now[0]
    run.settings.limits.deadline_minutes = 1
    assert not run.deadline_passed()
    now[0] += 61
    assert run.deadline_passed() and run.elapsed_s() == 61
    run.settings.limits.deadline_minutes = 0
    now[0] = run.started
    assert run.deadline_passed()


@pytest.mark.parametrize("event,expected", [
    ({"type": "stage", "name": "scout"}, "■ STAGE scout"),
    ({"type": "task_started", "id": "T03", "title": "Add login", "attempt": 2}, "▶ TASK T03 Add login (attempt 2)"),
    ({"type": "task_finished", "id": "T03", "status": "done"}, "✔ TASK T03 done"),
    ({"type": "gate_result", "ok": True}, "  ✓ gates passed"),
    ({"type": "gate_result", "ok": False, "notes": "lint"}, "  ✗ gates failed: lint"),
    ({"type": "pr", "url": "http://x/1", "merged": True, "mode": "github"}, "  ⇄ merged PR http://x/1"),
    ({"type": "pr", "merged": True, "mode": "local"}, "  ⇄ local merge"),
    ({"type": "llm_usage", "role": "coder", "prompt_tokens": 1234, "completion_tokens": 210, "seconds": 3.14},
     "  · coder 1234→210 tokens 3.1s"),
    ({"type": "report_sent", "ok": True}, "  ↑ report sent"),
    ({"type": "report_sent", "ok": False, "error": "boom"}, "  ↑ report failed: boom"),
    ({"type": "change_request_received", "id": "C1", "text": "do x"}, "  ✎ change request C1: do x"),
    ({"type": "change_request_applied", "id": "C1", "summary": "done"}, "  ✔ change request C1 applied: done"),
    ({"type": "human_input", "question": "q", "answer": "a"}, "  ✋ human: q → a"),
    ({"type": "mystery"}, "· mystery"),
])
def test_format_event(event, expected):
    assert format_event(event) == expected


def test_overloaded_retried_with_visible_decision(tmp_path):
    from llm import Overloaded
    calls = []

    def ask(station, system, prompt):
        calls.append(1)
        if len(calls) < 2:
            raise Overloaded("503")
        return "ok"

    run = make(tmp_path, asks={"coder": ask})
    run.sleep = lambda s: None
    assert run.call("coder", "plan", "s", "p") == "ok"
    texts = [e["text"] for e in run.log.since(0) if e["type"] == "decision"]
    assert any(t.startswith("model overloaded (coder) → waiting") for t in texts)

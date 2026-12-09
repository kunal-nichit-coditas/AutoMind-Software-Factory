import pytest

import config
import events
import llm
import runctx
from tests.fakes import FakeLLM


def test_create_makes_folder_and_events(tmp_path):
    run = runctx.Run.create("An Expense Splitter!", FakeLLM({}), tmp_path, echo=False)
    assert run.run_dir.name.endswith("-an-expense-splitter")
    assert (run.run_dir / "01-request.md").read_text(encoding="utf-8").strip() == "An Expense Splitter!"
    assert run.app_dir.is_dir()
    assert events.EventLog.load(run.run_dir / "events.jsonl")[0]["type"] == "run_started"


def test_call_llm_saves_transcript_and_emits(tmp_path):
    run = runctx.Run.create("x", FakeLLM({"spec": ["the reply"]}), tmp_path, echo=False)
    assert run.call_llm("spec", "SYS", "PROMPT") == "the reply"
    saved = (run.run_dir / "llm-calls" / "01-spec.md").read_text(encoding="utf-8")
    assert "SYS" in saved and "PROMPT" in saved and "the reply" in saved
    assert run.log.since(0)[-1] == {**run.log.since(0)[-1], "type": "llm_call", "file": "llm-calls/01-spec.md"}


def test_make_gemini_ask_without_key_raises_clear_error(monkeypatch):
    monkeypatch.setattr(config, "get_api_key", lambda *a, **k: None)
    with pytest.raises(llm.MissingKeyError, match=".env"):
        llm.make_gemini_ask()

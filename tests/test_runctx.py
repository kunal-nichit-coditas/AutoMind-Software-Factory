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


class _FakeCompletions:
    """Stands in for client.chat.completions: rate-limits `limited` times, then answers."""

    def __init__(self, limited: int):
        self.limited = limited

    def create(self, **kwargs):
        import httpx
        import openai
        if self.limited:
            self.limited -= 1
            response = httpx.Response(429, request=httpx.Request("POST", "https://example.invalid"))
            raise openai.RateLimitError("429 Too Many Requests", response=response, body=None)
        from types import SimpleNamespace
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="the reply"))])


def _fake_gemini(monkeypatch, limited: int) -> dict:
    """Patch openai.OpenAI with a fake client; return the kwargs it was built with."""
    from types import SimpleNamespace
    built = {}

    def fake_openai(**kwargs):
        built.update(kwargs)
        return SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions(limited)))

    monkeypatch.setattr(config, "get_api_key", lambda *a, **k: "SECRET-KEY-123")
    monkeypatch.setattr(llm.openai, "OpenAI", fake_openai)
    return built


def test_rate_limit_wait_is_a_visible_decision(tmp_path, monkeypatch):
    built = _fake_gemini(monkeypatch, limited=1)
    sleeps = []
    monkeypatch.setattr(runctx.time, "sleep", sleeps.append)
    run = runctx.Run.create("x", llm.make_gemini_ask(), tmp_path, echo=False)
    assert run.call_llm("spec", "SYS", "PROMPT") == "the reply"
    assert built["max_retries"] == 0  # the openai client must not retry silently
    assert sleeps == [llm.RETRY_WAIT_SECONDS]
    texts = [e["text"] for e in run.log.since(0) if e["type"] == "decision"]
    assert texts == [f"rate limited by Gemini → waiting {llm.RETRY_WAIT_SECONDS}s (retry 1/{llm.MAX_RETRIES})"]
    assert "SECRET-KEY-123" not in (run.run_dir / "events.jsonl").read_text(encoding="utf-8")


def test_rate_limit_gives_up_after_max_retries(tmp_path, monkeypatch):
    _fake_gemini(monkeypatch, limited=llm.MAX_RETRIES + 1)
    monkeypatch.setattr(runctx.time, "sleep", lambda s: None)
    run = runctx.Run.create("x", llm.make_gemini_ask(), tmp_path, echo=False)
    with pytest.raises(llm.RateLimited):
        run.call_llm("spec", "SYS", "PROMPT")
    assert len([e for e in run.log.since(0) if e["type"] == "decision"]) == llm.MAX_RETRIES


def test_request_without_letters_gets_fallback_slug(tmp_path):
    run = runctx.Run.create("!!!", FakeLLM({}), tmp_path, echo=False)
    assert run.slug == "run" and run.run_dir.name.endswith("-run")

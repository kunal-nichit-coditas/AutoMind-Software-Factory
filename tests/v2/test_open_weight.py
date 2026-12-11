"""Open-weight hardening: reasoning stripping, settings keys, Aider flags, metrics estimate."""
import json

import pytest

from v2.llm_roles import strip_reasoning
from v2.metrics import _add_usage
from v2.settings import ModelRole, Settings, load_settings
from v2.engine import AiderEngine
from tests.v2.test_engine import StubProxy, make_task


@pytest.mark.parametrize("tag", ["think", "thinking", "thought", "reasoning", "THOUGHT"])
def test_closed_blocks_removed(tag):
    assert strip_reasoning(f"<{tag}>a\nb</{tag}>\nanswer") == "answer"


def test_text_around_and_multiple_blocks():
    assert strip_reasoning("A <think>x</think> B <thought>y</thought> C") == "A  B  C"


def test_unchanged_without_tags():
    assert strip_reasoning("  plain reply\nline two ") == "plain reply\nline two"


def test_unclosed_leading_tag_dropped_to_blank_line():
    assert strip_reasoning("<thought>The user wants me\nto reply\n\nOK") == "OK"


def test_unclosed_leading_tag_with_nothing_after_keeps_text():
    assert "user wants" in strip_reasoning("<thought>The user wants OK")


def test_json_after_thought_parses():
    reply = '<thought>let me think {not json}</thought>\n{"a": 1}'
    assert json.loads(strip_reasoning(reply)) == {"a": 1}


def test_settings_parse_new_keys_and_defaults(tmp_path):
    path = tmp_path / "f.toml"
    path.write_text('[models.default]\nbase_url="u"\nmodel="m"\nkey_env="K"\n'
                    'reasoning_tag="thought"\ntimeout_s=900\n', encoding="utf-8")
    role = load_settings(path).role("coder")
    assert role.reasoning_tag == "thought" and role.timeout_s == 900
    assert ModelRole("u", "m", "K").reasoning_tag == "" and ModelRole("u", "m", "K").timeout_s == 600


def test_aider_command_passes_timeout():
    settings = Settings(models={"coder": ModelRole("http://x", "m", "K", timeout_s=900, reasoning_tag="thought")})
    cmd = AiderEngine(settings, StubProxy()).aider_command(make_task(), "msg.md")
    assert cmd[cmd.index("--timeout") + 1] == "900"
    assert "--reasoning-tag" not in cmd  # aider 0.86.2 has no such CLI flag


def test_metrics_use_estimate_when_flagged():
    tokens = {"by_role": {}, "prompt": 0, "completion": 0, "total": 0}
    event = {"role": "coder", "prompt_tokens": 5, "completion_tokens": 1,
             "completion_tokens_est": 100, "usage_estimated": True}
    _add_usage(tokens, event, Settings())
    assert tokens["completion"] == 100 and tokens["total"] == 105

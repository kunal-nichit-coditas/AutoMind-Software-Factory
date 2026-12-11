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
    cmd = AiderEngine(settings, StubProxy(900.0)).aider_command(make_task(), "msg.md")
    assert cmd[cmd.index("--timeout") + 1] == "900"
    assert cmd[cmd.index("--model-settings-file") + 1].replace("\\", "/").endswith("model-settings.yml")


def test_no_model_settings_flag_without_reasoning_tag():
    cmd = AiderEngine(Settings(models={"coder": ModelRole("http://x", "m", "K")}), StubProxy()).aider_command(
        make_task(), "msg.md")
    assert "--model-settings-file" not in cmd


def test_model_settings_file_written(tmp_path):
    from tests.v2.test_engine import make_python_repo, make_run
    settings = Settings(models={"coder": ModelRole("http://x", "gemma-4-31b-it", "K", reasoning_tag="thought")})
    run = make_run(make_python_repo(tmp_path), settings)
    AiderEngine(settings, StubProxy())._write_proxy_env(run)
    text = (run.factory_dir / "aider" / "model-settings.yml").read_text(encoding="utf-8")
    assert text == "- name: openai/gemma-4-31b-it\n  reasoning_tag: thought\n"


def test_metrics_use_estimate_when_flagged():
    tokens = {"by_role": {}, "prompt": 0, "completion": 0, "total": 0}
    event = {"role": "coder", "prompt_tokens": 5, "completion_tokens": 1,
             "completion_tokens_est": 100, "usage_estimated": True}
    _add_usage(tokens, event, Settings())
    assert tokens["completion"] == 100 and tokens["total"] == 105


def test_aider_waits_for_the_whole_failover_chain():
    """Aider's request timeout is the proxy's client timeout (every provider may be tried), and the
    subprocess gets that plus two minutes, never less than aider_s."""
    settings = Settings(models={"coder": ModelRole("http://x", "m", "K", timeout_s=180)})
    engine = AiderEngine(settings, StubProxy(2190.5))
    cmd = engine.aider_command(make_task(), "msg.md")
    assert cmd[cmd.index("--timeout") + 1] == "2190"
    assert engine.run_timeout_s() == 2190 + 120
    assert AiderEngine(settings, StubProxy(180.0)).run_timeout_s() == settings.timeouts.aider_s == 600


def test_aider_subprocess_gets_the_run_timeout(tmp_path, monkeypatch):
    from tests.v2.test_engine import make_python_repo, make_run
    from v2 import engine as engine_mod
    from v2.commands import CmdResult
    seen = {}
    monkeypatch.setattr(engine_mod.shutil, "which", lambda name: "aider")
    monkeypatch.setattr(engine_mod, "run_args",
                        lambda cmd, cwd, timeout, env: seen.setdefault("timeout", timeout) and CmdResult(
                            True, 0, "ok", 0.1, False))
    settings = Settings(models={"coder": ModelRole("http://x", "m", "K")})
    run = make_run(make_python_repo(tmp_path), settings)
    AiderEngine(settings, StubProxy(1000.0)).edit(run, make_task(files_to_edit=["calc.py"]), "do it")
    assert seen["timeout"] == 1120

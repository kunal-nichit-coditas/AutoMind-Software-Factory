"""Tests for v2 settings loading and the generalised env lookup."""
from pathlib import Path

import pytest

import config
from v2.settings import Settings, load_settings

ROOT = Path(__file__).resolve().parents[2]


def test_missing_file_gives_defaults(tmp_path):
    s = load_settings(tmp_path / "nope.toml")
    assert s.models == {}
    assert s.commands == {"install": "", "test": "", "lint": ""}
    assert s.report.interval_s == 180 and s.report.team == "AutoMind"
    assert s.git.merge_final and s.git.use_github_prs
    assert s.limits.max_tasks == 8 and s.limits.deadline_minutes == 150
    assert s.timeouts.aider_s == 600


def test_none_path_gives_defaults():
    assert isinstance(load_settings(None), Settings)


def test_role_falls_back_to_default_and_missing_raises(tmp_path):
    f = tmp_path / "factory.toml"
    f.write_text(
        '[models.default]\nbase_url = "http://x/v1"\nmodel = "m"\nkey_env = "K"\n'
        '[models.coder]\nbase_url = "http://y/v1"\nmodel = "c"\nkey_env = "K2"\nedit_format = "whole"\n'
        '[bogus]\nx = 1\n',
        encoding="utf-8",
    )
    s = load_settings(f)
    assert s.role("coder").model == "c" and s.role("coder").edit_format == "whole"
    assert s.role("planner").model == "m"
    assert s.role("planner").edit_format == "diff"
    empty = load_settings(None)
    with pytest.raises(KeyError, match="planner"):
        empty.role("planner")


def test_example_toml_loads():
    s = load_settings(ROOT / "factory.example.toml")
    assert s.limits.max_tasks == 8
    assert s.timeouts.test_s == 300


def test_get_env_case_insensitive_and_env_wins(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("My_Key=fromfile\nBLANK=\n", encoding="utf-8")
    monkeypatch.delenv("MY_KEY", raising=False)
    assert config.get_env("MY_KEY", env) == "fromfile"
    assert config.get_env("BLANK", env) is None
    monkeypatch.setenv("my_key", "fromenv")
    assert config.get_env("MY_KEY", env) == "fromenv"

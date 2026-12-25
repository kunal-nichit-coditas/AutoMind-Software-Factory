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
    assert s.limits.review_reworks == 2 and s.git.squash and s.git.wait_for_checks and s.git.checks_timeout_s == 900


def test_get_env_case_insensitive_and_env_wins(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("My_Key=fromfile\nBLANK=\n", encoding="utf-8")
    monkeypatch.delenv("MY_KEY", raising=False)
    assert config.get_env("MY_KEY", env) == "fromfile"
    assert config.get_env("BLANK", env) is None
    monkeypatch.setenv("my_key", "fromenv")
    assert config.get_env("MY_KEY", env) == "fromenv"


def test_new_git_and_limit_defaults_and_overrides(tmp_path):
    s = load_settings(None)
    assert s.limits.review_reworks == 2
    assert (s.git.squash, s.git.wait_for_checks, s.git.checks_timeout_s) == (True, True, 900)
    f = tmp_path / "factory.toml"
    f.write_text("[git]\nsquash = false\nwait_for_checks = false\nchecks_timeout_s = 60\nunknown = 1\n",
                 encoding="utf-8")
    git = load_settings(f).git
    assert (git.squash, git.wait_for_checks, git.checks_timeout_s, git.merge_final) == (False, False, 60, True)


def test_example_reviewer_uncommented_is_independent_of_the_coder(tmp_path):
    """The commented [models.coder] and [models.reviewer] examples load and name different providers."""
    text = (ROOT / "factory.example.toml").read_text(encoding="utf-8")
    blocks = [text[text.index(f"# [models.{role}]"):].split("# (or")[0].split("\n\n")[0] for role in ("coder", "reviewer")]
    f = tmp_path / "factory.toml"
    f.write_text("\n".join(line.removeprefix("# ") for block in blocks for line in block.splitlines()), encoding="utf-8")
    s = load_settings(f)
    assert s.role("coder").output_cap("coder") == 32000
    assert s.role("coder").base_url != s.role("reviewer").base_url
    assert s.role("coder").model != s.role("reviewer").model

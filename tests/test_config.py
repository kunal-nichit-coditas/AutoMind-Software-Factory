import config


def test_read_env_file_parses_and_strips_quotes(tmp_path):
    f = tmp_path / ".env"
    f.write_text('# comment\n\nGemini_API_Key="abc123"\nOTHER=x=y\n', encoding="utf-8")
    assert config.read_env_file(f) == {"Gemini_API_Key": "abc123", "OTHER": "x=y"}


def test_read_env_file_missing_returns_empty(tmp_path):
    assert config.read_env_file(tmp_path / "nope") == {}


def test_get_api_key_from_env_file_case_insensitive(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=k1\n", encoding="utf-8")
    assert config.get_api_key(f) == "k1"


def test_get_api_key_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "fromenv")
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=fromfile\n", encoding="utf-8")
    assert config.get_api_key(f) == "fromenv"


def test_get_api_key_missing_or_blank_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=\n", encoding="utf-8")
    assert config.get_api_key(f) is None

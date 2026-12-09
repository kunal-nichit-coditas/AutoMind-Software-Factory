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


def test_read_env_file_with_bom(tmp_path):
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=k1\n", encoding="utf-8-sig")
    assert config.read_env_file(f) == {"Gemini_API_Key": "k1"}


def test_read_env_file_utf16_gives_clear_error(tmp_path):
    import pytest
    f = tmp_path / ".env"; f.write_text("Gemini_API_Key=k1\n", encoding="utf-16")  # what PowerShell 5.1 `>` writes
    with pytest.raises(config.EnvFileError, match="UTF-8"):
        config.read_env_file(f)


def test_unreadable_env_file_reported_like_a_missing_key(monkeypatch):
    import pytest
    import llm

    def unreadable(*args, **kwargs):
        raise config.EnvFileError("save .env as UTF-8")

    monkeypatch.setattr(config, "get_api_key", unreadable)
    with pytest.raises(llm.MissingKeyError, match="UTF-8"):
        llm.make_gemini_ask()

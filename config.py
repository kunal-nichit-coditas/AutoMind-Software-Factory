"""Central settings for the software factory, plus a tiny .env loader."""
import os
from pathlib import Path

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
MODEL = "gemini-3.5-flash"  # confirmed against the live model list; gemini-2.5-flash now 404s for new keys
API_KEY_NAME = "GEMINI_API_KEY"

MAX_TEST_ATTEMPTS = 3
MAX_REVIEW_REWORKS = 1
PYTEST_TIMEOUT = 60  # seconds

UI_HOST = "127.0.0.1"
UI_PORT = 8765

ROOT = Path(__file__).resolve().parent
RUNS_DIR = ROOT / "runs"
DEMO_RUNS_DIR = ROOT / "demo-runs"


class EnvFileError(Exception):
    """The .env file exists but cannot be read as text."""


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Skips blanks and # comments, strips quotes. Missing file gives {}."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    try:
        text = path.read_text(encoding="utf-8-sig")  # -sig: also accept a UTF-8 file with a BOM
    except UnicodeDecodeError:
        raise EnvFileError(
            f"{path.name} is not UTF-8 (PowerShell 5.1 `>` writes UTF-16). Save it as UTF-8, "
            "e.g. in Notepad: Save as > Encoding: UTF-8."
        ) from None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def get_env(name: str, env_file: Path = ROOT / ".env") -> str | None:
    """Find a variable (case-insensitive name). Real environment wins over the env file; blank is None."""
    wanted = name.lower()
    for key, value in os.environ.items():
        if key.lower() == wanted and value:
            return value
    for key, value in read_env_file(env_file).items():
        if key.lower() == wanted and value:
            return value
    return None


def get_api_key(env_file: Path = ROOT / ".env") -> str | None:
    """Find the Gemini API key (see get_env)."""
    return get_env(API_KEY_NAME, env_file)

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


def read_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines. Skips blanks and # comments, strips quotes. Missing file gives {}."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def get_api_key(env_file: Path = ROOT / ".env") -> str | None:
    """Find the API key (case-insensitive name). Real environment wins over the env file."""
    wanted = API_KEY_NAME.lower()
    for name, value in os.environ.items():
        if name.lower() == wanted and value:
            return value
    for name, value in read_env_file(env_file).items():
        if name.lower() == wanted and value:
            return value
    return None

"""The run context: one folder per run, plus the log and the LLM function."""
import re
import time
from pathlib import Path

from events import EventLog
from llm import MAX_RETRIES, RETRY_WAIT_SECONDS, Ask, RateLimited


class Run:
    """Everything a station needs: where to write, how to log, how to ask the model."""

    def __init__(self, run_dir: Path, log: EventLog, ask: Ask, slug: str = "run"):
        self.run_dir = run_dir
        self.slug = slug  # short name from the request, used for the folder and the zip
        self.app_dir = run_dir / "app"
        self.log = log
        self.ask = ask
        self._llm_calls = 0
        self.code_attempts = 0  # counts code attempts across the whole run, so files never overwrite

    @classmethod
    def create(cls, request: str, ask: Ask, runs_dir: Path, echo: bool = True) -> "Run":
        slug = re.sub(r"[^a-z0-9]+", "-", request.lower())[:40].strip("-") or "run"  # "!!!" has no letters
        run_dir = Path(runs_dir) / f"{time.strftime('%Y%m%d-%H%M%S')}-{slug}"
        (run_dir / "app").mkdir(parents=True)
        (run_dir / "llm-calls").mkdir()
        run = cls(run_dir, EventLog(run_dir / "events.jsonl", echo=echo), ask, slug)
        run.save("01-request.md", request + "\n")
        run.log.emit("run_started", request=request)
        return run

    def call_llm(self, station: str, system: str, prompt: str) -> str:
        """Ask the model, keep a readable transcript, log the call."""
        reply = self._ask_with_retries(station, system, prompt)
        self._llm_calls += 1
        rel_path = f"llm-calls/{self._llm_calls:02d}-{station}.md"
        self.save(rel_path, f"## System\n\n{system}\n\n## Prompt\n\n{prompt}\n\n## Reply\n\n{reply}\n")
        self.log.emit("llm_call", station=station, file=rel_path)
        return reply

    def _ask_with_retries(self, station: str, system: str, prompt: str) -> str:
        """Wait and retry when rate limited, logging each wait so the dashboard shows it."""
        for retry in range(1, MAX_RETRIES + 1):
            try:
                return self.ask(station, system, prompt)
            except RateLimited:
                self.log.emit("decision", text=f"rate limited by Gemini → waiting {RETRY_WAIT_SECONDS}s "
                                               f"(retry {retry}/{MAX_RETRIES})")
                time.sleep(RETRY_WAIT_SECONDS)
        return self.ask(station, system, prompt)  # last try; a RateLimited error now ends the run

    def save(self, rel_path: str, text: str) -> str:
        path = self.run_dir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return rel_path

    def rel(self, path: Path) -> str:
        return Path(path).relative_to(self.run_dir).as_posix()

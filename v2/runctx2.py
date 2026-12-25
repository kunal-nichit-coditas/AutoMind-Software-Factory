"""The v2 run context: a `factory-logs/` folder inside the target repo, the log and the model calls."""
import hashlib
import json
import time
from pathlib import Path

from events import EventLog
from factory import HumanAsk
from files import safe_path
from llm import MAX_RETRIES, RETRY_WAIT_SECONDS, Ask, Overloaded, RateLimited
from v2.repo import git
from v2.settings import Settings


STATE_FILE = "run-state.json"  # in factory-logs/: what `v2/resume.py` needs to continue an interrupted run


def _stamp() -> str:
    """The current second as `<YYYYMMDD-HHMMSS>` (tests replace this)."""
    return time.strftime("%Y%m%d-%H%M%S")


def unique_run_id(repo: Path) -> str:
    """`<YYYYMMDD-HHMMSS>`, with `-2`, `-3`, ... added while its branch or `factory-logs/runs/` folder already exists."""
    base = _stamp()
    run_id, n = base, 1
    while (git(["rev-parse", "--verify", "-q", f"refs/heads/automind/run-{run_id}"], repo, check=False)
           or (repo / "factory-logs" / "runs" / run_id).exists()):
        n += 1
        run_id = f"{base}-{n}"
    return run_id


def json_object(reply: str) -> dict:
    """The JSON object in a model's reply, prose and code fences around it ignored; {} when there is none."""
    start, end = reply.find("{"), reply.rfind("}")
    if start == -1 or end <= start:
        return {}
    try:
        data = json.loads(reply[start:end + 1])
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def problem_fingerprint(problem: str) -> str:
    """The same for the same problem text, whatever its line ends and spacing."""
    return hashlib.sha256(" ".join(problem.split()).encode("utf-8")).hexdigest()


class RunV2:
    """Everything a v2 stage needs: where to write, how to log, which model to ask, when to stop."""

    def __init__(self, repo: Path, settings: Settings, asks: dict[str, Ask], log: EventLog,
                 human: HumanAsk | None = None, run_id: str = ""):
        self.repo = repo
        self.factory_dir = repo / "factory-logs"
        self.settings = settings
        self.asks = asks
        self.log = log
        self.human = human
        self.run_id = run_id
        self.integration_branch = f"automind/run-{run_id}"
        self.base_sha = ""  # the commit the work started from (a resumed run keeps the original one)
        self.resumed_from: list[str] = []  # ids of the interrupted runs this one continues, oldest first
        self.started = time.time()
        self.sleep = time.sleep  # tests replace these two
        self.clock = time.time
        self._llm_calls = 0

    @classmethod
    def create(cls, repo: Path, settings: Settings, asks: dict[str, Ask], human: HumanAsk | None = None,
               echo: bool = True, run_id: str | None = None, resumed_from: list[str] | None = None) -> "RunV2":
        repo = Path(repo)
        run_id = run_id or unique_run_id(repo)
        factory_dir = repo / "factory-logs"
        for sub in ("llm-calls", "inbox", "changes"):
            (factory_dir / sub).mkdir(parents=True, exist_ok=True)
        log = EventLog(factory_dir / "events.jsonl", echo=echo)
        run = cls(repo, settings, asks, log, human, run_id)
        run.resumed_from = list(resumed_from or [])
        extra = {"resumed_from": run.resumed_from} if run.resumed_from else {}
        log.emit("run_started", repo=str(repo), mode="v2", run_id=run_id, **extra)
        return run

    def call(self, role: str, station: str, system: str, prompt: str) -> str:
        """Ask the model for `role`, keep a readable transcript, log the call."""
        if role not in self.asks:
            raise KeyError(f"no model ask configured for role '{role}'")
        reply = self._ask_with_retries(role, station, system, prompt)
        self._llm_calls += 1
        rel_path = f"llm-calls/{self._llm_calls:02d}-{station}.md"
        self.save(rel_path, f"## System\n\n{system}\n\n## Prompt\n\n{prompt}\n\n## Reply\n\n{reply}\n")
        self.log.emit("llm_call", station=station, file=rel_path)
        return reply

    def _ask_with_retries(self, role: str, station: str, system: str, prompt: str) -> str:
        """Wait and retry when rate limited, logging each wait so the dashboard shows it."""
        ask = self.asks[role]
        for retry in range(1, MAX_RETRIES + 1):
            try:
                return ask(station, system, prompt)
            except RateLimited as error:  # includes Overloaded
                what = "model overloaded" if isinstance(error, Overloaded) else "rate limited"
                self.log.emit("decision", text=f"{what} ({role}) → waiting {RETRY_WAIT_SECONDS}s "
                                               f"(retry {retry}/{MAX_RETRIES})")
                self.sleep(RETRY_WAIT_SECONDS)
        return ask(station, system, prompt)  # last try; a RateLimited error now ends the run

    def save(self, rel: str, text: str) -> str:
        """Write a file under `factory-logs/`; paths that escape it are refused."""
        path = safe_path(self.factory_dir, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return rel

    def save_state(self, problem: str) -> None:
        """The plan exists: from now on this run can be resumed when it is interrupted."""
        state = {"status": "RUNNING", "run_id": self.run_id, "resumed_from": self.resumed_from,
                 "problem_sha256": problem_fingerprint(problem), "default": self.integration_branch,
                 "base_sha": self.base_sha}
        self.save(STATE_FILE, json.dumps(state, indent=2) + "\n")

    def mark_ended(self, status: str) -> None:
        """Record how the run ended (nothing to do before the plan exists)."""
        path = self.factory_dir / STATE_FILE
        if path.is_file():
            state = json.loads(path.read_text(encoding="utf-8"))
            self.save(STATE_FILE, json.dumps({**state, "status": status}, indent=2) + "\n")

    def ask_human(self, question: str) -> str | None:
        """Ask the person; None when nobody is there (logged) or nobody answered in time."""
        if self.human is None:
            self.log.emit("decision", text=f"no human available → assuming (question: {question})")
            return None
        answer = self.human(question)
        if answer is None:  # asked, but nobody answered in time: the caller assumes
            return None
        self.log.emit("human_input", question=question, answer=answer)
        return answer

    def elapsed_s(self) -> float:
        return self.clock() - self.started

    def deadline_passed(self) -> bool:
        return self.elapsed_s() >= self.settings.limits.deadline_minutes * 60

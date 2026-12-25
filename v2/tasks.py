"""The task list shared by the planner and the engine: `factory-logs/tasks.json` plus a readable `tasks.md`."""
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from v2.runctx2 import RunV2


@dataclass
class Task:
    id: str
    title: str
    goal: str
    files_to_edit: list[str]
    files_to_read: list[str]
    acs: list[str]
    test_expectation: str
    no_test: bool = False
    depends_on: list[str] = field(default_factory=list)
    status: str = "pending"
    notes: str = ""

    def criteria(self) -> set[str]:
        """The ids in `acs`, which may hold `AC1` or `AC1: the whole text`."""
        return set(re.findall(r"\bAC\d+\b", " ".join(self.acs)))


def cell(text: str) -> str:
    """Text for one Markdown table cell."""
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(tasks: list[Task]) -> str:
    lines = ["# Tasks", "", "| ID | Title | Files | ACs | Status |", "| --- | --- | --- | --- | --- |"]
    for task in tasks:
        lines.append(f"| {task.id} | {cell(task.title)} | {cell(', '.join(task.files_to_edit))} | "
                     f"{', '.join(task.acs)} | {task.status} |")
    return "\n".join(lines) + "\n"


def save_tasks(run: RunV2, tasks: list[Task]) -> None:
    run.save("tasks.json", json.dumps([asdict(t) for t in tasks], indent=2, ensure_ascii=False) + "\n")
    run.save("tasks.md", render_markdown(tasks))


def load_tasks(run: RunV2) -> list[Task]:
    return read_tasks(run.factory_dir)


def read_tasks(factory_dir: Path) -> list[Task]:
    data = json.loads((factory_dir / "tasks.json").read_text(encoding="utf-8"))
    return [Task(**item) for item in data]

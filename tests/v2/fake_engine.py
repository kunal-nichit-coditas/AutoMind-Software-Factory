"""A scripted code engine for tests: no Aider, no model."""
from dataclasses import replace
from pathlib import Path

from v2.engine import EditResult, changed_files
from v2.runctx2 import RunV2
from v2.tasks import Task


class FakeEngine:
    """`script[task_id]` is a list of edits, one `{path: content}` dict per call; None deletes a file.

    A `(edits, flags)` tuple also sets EditResult fields, e.g. `({}, {"truncated": True})`."""

    def __init__(self, script: dict[str, list]):
        self.script = script
        self.calls: list[tuple[str, str]] = []
        self._used: dict[str, int] = {}

    def edit(self, run: RunV2, task: Task, instructions: str) -> EditResult:
        self.calls.append((task.id, instructions))
        index = self._used.get(task.id, 0)
        self._used[task.id] = index + 1
        edits = self.script.get(task.id, [])
        if index >= len(edits):
            return EditResult(False, [], "fake engine: no scripted edit left", 0.0)
        files, flags = edits[index] if isinstance(edits[index], tuple) else (edits[index], {})
        for rel, content in files.items():
            path = Path(run.repo) / rel
            if content is None:
                path.unlink(missing_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8", newline="\n")
        result = EditResult(True, changed_files(run.repo), "fake edit applied", 0.0)
        return replace(result, **flags)

    def repo_map(self, run: RunV2) -> str:
        return "FAKE MAP"

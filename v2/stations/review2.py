"""Task review: a reviewer model reads one task's diff and approves it or asks for changes."""
from __future__ import annotations

import re

from stations.s5_review import parse_verdict
from v2.runctx2 import RunV2
from v2.standards import guidance_for
from v2.stations.accept import ac_lines
from v2.stations.scout import CodebaseInfo
from v2.tasks import Task

DIFF_CHARS = 40_000

SYSTEM = """You are the code reviewer of a software factory. You review ONE small task's change to an
existing codebase. You get the task (goal, acceptance criteria, test expectation), the codebase's
conventions, the results of the deterministic gates (lint, tests) and the diff.

- Check each acceptance criterion listed for this task: is it met by the diff? Is it tested?
- CHANGES_REQUESTED throws the work away if it is not resolved. Use it ONLY for a defect: a listed criterion
  (or a test the task asked for) that is not met, a real bug you can point at in the diff,
  or an empty or missing implementation.
- Treat a violation of an applicable project standard as a defect.
- For each defect name the file and the problem, and say what to do. If you cannot, it is not a defect.
- Style, naming, refactoring, extra tests, extra features and doubts are never defects: put them under
  "Notes (non-blocking)" and still approve.
- Do not request changes for code you cannot see because the diff is marked as truncated.
- "tests NOT RUN" in the gate results means nothing was executed: read the code with extra care, but that
  alone is not a defect.
- The last line of your reply must be exactly `VERDICT: APPROVE` or `VERDICT: CHANGES_REQUESTED`."""


def criteria_text(run: RunV2, task: Task) -> list[str]:
    """The task's acceptance criteria in words: ids (`AC1`) are replaced by their line in the spec.
    An unknown id, or any id when there is no spec, stays as it is."""
    spec = run.factory_dir / "02-spec.md"
    lines = ac_lines(spec.read_text(encoding="utf-8")) if spec.is_file() else {}
    return [re.sub(r"^\d+[.)]\s*", "", lines.get(ac.strip(), ac)) for ac in task.acs]


def _prompt(task: Task, diff: str, info: CodebaseInfo, gate_summary: str, standards: str, criteria: list[str]) -> str:
    acs = "\n".join(f"- {ac}" for ac in criteria) or "- (none listed)"
    if len(diff) > DIFF_CHARS:
        diff = diff[:DIFF_CHARS] + "\n... [diff truncated]"
    return (f"## Task {task.id}: {task.title}\n{task.goal}\n\n"
            f"## Acceptance criteria for this task\n{acs}\n\n"
            f"## Test expectation\n{'No test required for this task.' if task.no_test else task.test_expectation}\n\n"
            f"## Codebase conventions\n{info.conventions() or '(none recorded)'}\n\n"
            f"{standards + chr(10) * 2 if standards else ''}"
            f"## Gate results\n{gate_summary or '(not given)'}\n\n"
            f"## Diff\n```diff\n{diff}\n```\n")


def review_task(run: RunV2, task: Task, diff: str, info: CodebaseInfo, gate_summary: str = "") -> tuple[str, str]:
    """Return (verdict, review text) and save it as `factory-logs/reviews/<task>-<n>.md`.

    A reply without a verdict line counts as CHANGES_REQUESTED.
    """
    prompt = _prompt(task, diff, info, gate_summary, guidance_for(info, run.settings), criteria_text(run, task))
    text = run.call("reviewer", "review", SYSTEM, prompt)
    verdict = parse_verdict(text)
    if verdict is None:
        verdict = "CHANGES_REQUESTED"
        run.log.emit("decision", text=f"{task.id}: reviewer gave no verdict → treating as CHANGES_REQUESTED")
    round_no = len(list((run.factory_dir / "reviews").glob(f"{task.id}-*.md"))) + 1
    run.save(f"reviews/{task.id}-{round_no}.md", f"# Review {task.id} round {round_no}: {verdict}\n\n{text.rstrip()}\n")
    return verdict, text

"""Station 5: review the code and tests against the spec and give a verdict."""
import re

import files
from runctx import Run

SYSTEM = """You are a code reviewer. Check the program and its tests against the spec.

- Go through each acceptance criterion and say whether the code and the tests satisfy it.
- A defect is: an acceptance criterion not met, a failing test, an acceptance criterion with no test, or a crash / wrong output.
- Failing tests are always a defect. Passing tests alone do not prove the criteria are met: check the code too.
- If there are defects, list each required change concretely (file, what is wrong, what to do).
- Approve when there are no real defects. Never request changes for style or taste.
- Put optional suggestions under "Notes (non-blocking)". If only notes remain, still approve.
- The last line of your reply must be exactly `VERDICT: APPROVE` or `VERDICT: CHANGES_REQUESTED` - no bold, backticks, quotes or trailing text."""

# One line only: [ \t] (not \s) so a match can never span lines. Tolerates **bold**, `backticks`, a trailing dot.
VERDICT_LINE = re.compile(r"^[ \t*`]*VERDICT:[ \t*`]*(APPROVE|CHANGES_REQUESTED)[ \t*`.]*$", flags=re.I | re.M)


def parse_verdict(text: str) -> str | None:
    """The last `VERDICT:` line's value (APPROVE / CHANGES_REQUESTED), or None when there is none."""
    matches = VERDICT_LINE.findall(text or "")
    return matches[-1].upper() if matches else None


def review(run: Run, spec: str, test_output: str, round_no: int) -> tuple[str, str]:
    """Returns (verdict, review_text). A missing verdict counts as CHANGES_REQUESTED."""
    run.log.emit("station_started", station="review", attempt=round_no)
    prompt = f"Spec:\n{spec}\n\nCode:\n{files.read_tree(run.app_dir)}\n\nTest output:\n{test_output}\n"
    text = run.call_llm("review", SYSTEM, prompt)
    verdict = parse_verdict(text)
    if verdict is None:
        verdict = "CHANGES_REQUESTED"
        run.log.emit("decision", text="reviewer gave no verdict; treating as CHANGES_REQUESTED")
    run.save(f"06-review-{round_no}.md", text.rstrip() + "\n")
    run.log.emit("station_finished", station="review", status="passed" if verdict == "APPROVE" else "failed")
    return verdict, text

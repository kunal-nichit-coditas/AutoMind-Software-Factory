"""Station 5: review the code and tests against the spec and give a verdict."""
import re

import files
from runctx import Run

SYSTEM = """You are a code reviewer. Check the program and its tests against the spec.

- Go through each acceptance criterion and say whether the code and the tests satisfy it.
- If changes are needed, list each one concretely (file, what is wrong, what to do).
- Request changes only for real defects against the spec. Do not request changes for style or taste.
- End with exactly one line, either:
VERDICT: APPROVE
VERDICT: CHANGES_REQUESTED"""

VERDICT_LINE = re.compile(r"^VERDICT:\s*(APPROVE|CHANGES_REQUESTED)\s*$", flags=re.I | re.M)


def review(run: Run, spec: str, test_output: str, round_no: int) -> tuple[str, str]:
    """Returns (verdict, review_text). A missing verdict counts as CHANGES_REQUESTED."""
    run.log.emit("station_started", station="review", attempt=round_no)
    prompt = f"Spec:\n{spec}\n\nCode:\n{files.read_tree(run.app_dir)}\n\nTest output:\n{test_output}\n"
    text = run.call_llm("review", SYSTEM, prompt)
    matches = VERDICT_LINE.findall(text)
    if matches:
        verdict = matches[-1].upper()
    else:
        verdict = "CHANGES_REQUESTED"
        run.log.emit("decision", text="reviewer gave no verdict; treating as CHANGES_REQUESTED")
    run.save(f"06-review-{round_no}.md", text.rstrip() + "\n")
    run.log.emit("station_finished", station="review", status="passed" if verdict == "APPROVE" else "failed")
    return verdict, text

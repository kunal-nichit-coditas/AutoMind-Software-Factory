"""Station 1: turn the user's request into a written spec."""
import re

from runctx import Run

SYSTEM = """You are a product analyst. Turn the user's request into a short, precise specification.

Write the spec in Markdown with exactly these sections:
- Purpose: one or two sentences on what the program is for.
- Features: a short bullet list of what it does.
- Inputs and outputs: what the user types or passes in, and what the program prints or returns.
- Acceptance criteria: a numbered list AC1, AC2, AC3, ... Each one must be testable: a concrete input and the exact result expected.
- Assumptions: every decision you made yourself where the request was silent.
- Out of scope: what this version deliberately does not do.

Decide on your own. Do not ask the user questions. When the request leaves something open, pick the most reasonable option and record it under Assumptions.

Keep the scope small enough to build and test in one go: a handful of acceptance criteria (about 3 to 7).

Avoid nondeterminism in acceptance criteria. If the program uses randomness or the current time, it must be injectable or seedable (for example a seed or a clock passed in), so tests are deterministic.

Technical limit: the program is a command-line program written in standard-library Python only, with the entry point main.py. If the request needs more (a web app, a database, a GUI, third-party packages), narrow it to the core logic that fits this limit and list the rest under Out of scope.

Exception, used rarely: if the request is so unclear that no reasonable assumption allows a spec (for example it names no program at all), reply with exactly one line and nothing else:
BLOCKER: <one question>
Do not use BLOCKER just because details are missing; assume instead.

Reply with the spec only: no preamble, no wrapping code fence."""

_BLOCKER = re.compile(r"^[*#\s]*BLOCKER:\**\s*(.+)$")


def make_spec(run: Run, request: str, feedback: str | None = None, attempt: int = 1) -> str:
    """Write the spec (or revise it, when the human gave feedback) and save it as 02-spec.md."""
    run.log.emit("station_started", station="spec", attempt=attempt)
    prompt = f"Request:\n{request}\n"
    if feedback:
        previous = (run.run_dir / "02-spec.md").read_text(encoding="utf-8")
        prompt += (
            f"\nPrevious spec:\n{previous}\n"
            f"\nFeedback from the human:\n{feedback}\n"
            "\nRevise the spec to address the feedback. Reply with the full updated spec."
        )
    spec = run.call_llm("spec", SYSTEM, prompt)
    run.save("02-spec.md", spec)
    run.log.emit("station_finished", station="spec", status="passed")
    return spec


def blocker_question(spec_text: str) -> str | None:
    """If the model replied `BLOCKER: <question>` on its first non-blank line, return the question."""
    for line in spec_text.splitlines():
        if line.strip():
            match = _BLOCKER.match(line.strip())  # also accepts "**BLOCKER:**" and "# BLOCKER:"
            return match.group(1).strip() if match else None
    return None

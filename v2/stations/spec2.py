"""Spec station (v2): problem statement + codebase notes -> `factory-logs/02-spec.md`."""
from v2.runctx2 import RunV2
from v2.stations.accept import ac_ids, label_acceptance_criteria
from v2.standards import guidance_for
from v2.stations.scout import CodebaseInfo

NOTES_CHARS = 8000

SYSTEM = """You are a product analyst working on an EXISTING codebase. Turn the problem statement into a short, precise specification.

Write the spec in Markdown with exactly these sections:
- Goal: one or two sentences on what must change or be added.
- Acceptance criteria: a numbered list in which you label every criterion AC1, AC2, AC3, ... (write "1. AC1: ...", "2. AC2: ..."). Each one must be testable with the project's existing test runner: a concrete input and the exact result expected.
- Assumptions: every decision you made yourself where the problem statement was silent.
- Out of scope: what this change deliberately does not do.

Reuse the existing modules and conventions described in the codebase notes; do not propose a rewrite. Keep the scope to the problem statement and nothing more. Aim for about 3 to 7 acceptance criteria.

Never drop, weaken or redefine anything the problem statement explicitly asks for (for example "saved on the server" must stay server-side storage, never browser storage). Assumptions only fill gaps the statement leaves open; "Out of scope" must never contain an explicit requirement. If the codebase lacks a piece the requirement needs, include the smallest addition that provides it, following the codebase's conventions. Each acceptance criterion must be testable in the project's test environment (do not rely on browser-only APIs in tests that run in Node).

Decide on your own and record assumptions. Exception, used rarely: if the problem statement is so unclear that no reasonable assumption allows a spec, reply with exactly one line and nothing else:
BLOCKER: <one question>

Reply with the spec only: no preamble, no wrapping code fence."""


def make_spec(run: RunV2, problem: str, info: CodebaseInfo, feedback: str | None = None, attempt: int = 1) -> str:
    """Write the spec (or revise it after human feedback) and save it as 02-spec.md."""
    run.log.emit("stage", name="spec")
    run.log.emit("station_started", station="spec", attempt=attempt)
    notes_path = run.factory_dir / "01-codebase.md"
    notes = notes_path.read_text(encoding="utf-8") if notes_path.exists() else info.notes
    commands = "\n".join(f"- {name}: {cmd}" for name, cmd in info.commands.items()) or "(none detected)"
    prompt = (f"Problem statement:\n{problem}\n\nCodebase notes:\n{notes[:NOTES_CHARS]}\n\n"
              f"Detected commands:\n{commands}\n")
    standards = guidance_for(info, run.settings)
    if standards:
        prompt += f"\n{standards}\n\nThe spec must respect these standards.\n"
    if feedback:
        spec_path = run.factory_dir / "02-spec.md"
        previous = spec_path.read_text(encoding="utf-8") if spec_path.exists() else ""
        prompt += (f"\nPrevious spec:\n{previous}\n\nFeedback from the human:\n{feedback}\n"
                   "\nRevise the spec to address the feedback. Reply with the full updated spec.")
    spec = run.call("planner", "spec", SYSTEM, prompt)
    labelled = label_acceptance_criteria(spec)  # weaker models write a plain numbered list
    if labelled != spec:
        run.log.emit("decision", text=f"spec criteria had no AC ids → labelled {', '.join(ac_ids(labelled))}")
        spec = labelled
    run.save("02-spec.md", spec)
    run.log.emit("station_finished", station="spec", status="passed")
    return spec

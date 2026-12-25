"""Accept station: is the whole change done? Full tests + lint, then the reviewer checks every AC.

The reviewer sees the spec's acceptance criteria and the diff of the integration branch against the
default branch, and answers with a JSON object `{"AC1": {"met": true, "evidence": "..."}, ...}` (the short
form `{"AC1": true}` is read too). Anything it does not clearly mark as met counts as not met.

Tests that could not run at the baseline get another chance here. When they still do not run, the result
says NOT RUN and why; it never says "ok".

Criteria need ids (AC1, AC2, ...). A model that wrote a plain numbered list gets them added here
(`label_acceptance_criteria`); a spec with no list at all falls back to the ids in the reviewer's reply.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from v2.commands import parse_test_counts, run_cmd
from v2.repo import diff, factory_base
from v2.runctx2 import RunV2, json_object
from v2.stations.gates import GATE_ENV, GateResult, check_tests
from v2.stations.scout import NO_TEST_COMMAND, CodebaseInfo, run_suite
from v2.tasks import cell

DIFF_CHARS = 120_000  # a full-stack feature is large; the reviewer models take 128k+ tokens
NOTES_CHARS = 2000
TEST_OUTPUT_CHARS = 3000  # the end of a failing run's output, for the follow-up task
TRUE_WORDS = {"true", "yes", "met", "pass", "passed", "ok"}
AC_ID = re.compile(r"\bAC\d+\b")
# "Acceptance criteria" as a Markdown heading, a bold line or a plain line, with or without a colon
AC_HEADING = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\*\*|__)?\s*acceptance criteria\s*:?\s*(?:\*\*|__)?\s*:?\s*$", re.I)
# "AC7 & AC8: ..." inside the reviewer's notes: where the text about those criteria starts
AC_LABEL = re.compile(r"\bAC\d+\b(?:\s*(?:,|&|/|and)\s*AC\d+\b)*\s*:")
LIST_ITEM = re.compile(r"^(\s*)(\d+[.)]|[-*+])\s+(.*)$")

SYSTEM = """You are the acceptance reviewer of a software factory. You get a spec with acceptance criteria
(AC1, AC2, ...), the results of the full test and lint run, and the whole diff of the finished work
against the default branch. For each acceptance criterion decide: is it met by this diff? When the tests were
NOT RUN, nothing was executed: read the code with extra care and never assume that it works.

Reply with a JSON object ONLY (no prose, no code fence), one key per criterion, plus "notes" (general remarks).
The evidence names the file and what proves the criterion, or exactly what is missing or wrong:
{"AC1": {"met": true, "evidence": "calc.py: mul() returns the product, tested in test_mul.py"},
 "AC2": {"met": false, "evidence": "calc.py: div() does not handle b == 0"}, "notes": ""}"""


@dataclass
class AcceptResult:
    acs: dict[str, bool]
    tests_ok: bool
    lint_ok: bool
    notes: str = ""
    passed: int = 0
    failed: int = 0
    test_summary: str = ""
    failing: list[str] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)  # per criterion: the reviewer's reason
    tests_not_run: str = ""  # why the tests did not run; tests_ok then says nothing about the tests
    test_output: str = ""  # the end of a failing run's output
    unavailable: bool = False  # the reviewer could not be asked: every AC counts as not met, no follow-ups

    def failed_acs(self) -> list[str]:
        return [ac for ac, met in self.acs.items() if not met]

    def tests_text(self) -> str:
        """The test result in words, for the reviewer, acceptance.md and REPORT.md."""
        if self.tests_not_run:
            return f"NOT RUN: {self.tests_not_run}"
        return f"{self.test_summary} ({'ok' if self.tests_ok else 'NOT ok'})"


def label_acceptance_criteria(spec: str) -> str:
    """Give unlabelled criteria ids: the list items under an "Acceptance criteria" heading become
    `AC1: ...`, `AC2: ...`. A spec that already has AC ids (or has no such heading) is returned unchanged."""
    if AC_ID.search(spec):
        return spec
    lines = spec.split("\n")
    start = next((i for i, line in enumerate(lines) if AC_HEADING.match(line)), None)
    if start is None:
        return spec
    number, indent = 0, None
    for i in range(start + 1, len(lines)):
        line = lines[i]
        item = LIST_ITEM.match(line)
        if item and (indent is None or len(item.group(1)) == indent):
            number += 1
            indent = len(item.group(1))
            lines[i] = f"{item.group(1)}{item.group(2)} AC{number}: {item.group(3)}"
        elif line.strip() and not line[:1].isspace() and (number or line.lstrip().startswith("#")):
            break  # the next section (a heading or an unindented line after the list)
    return "\n".join(lines)


def ac_ids(spec: str) -> list[str]:
    """The acceptance criteria ids in the spec, in order of first mention."""
    return list(dict.fromkeys(AC_ID.findall(spec)))


def ac_lines(spec: str) -> dict[str, str]:
    """`ACn` -> the spec line that defines it (its first mention); unlabelled lists are labelled first."""
    lines = {}
    for line in label_acceptance_criteria(spec).splitlines():
        for ac in AC_ID.findall(line):
            lines.setdefault(ac, line.strip(" -*\t"))
    return lines


def reply_ids(reply: str) -> list[str]:
    """The `ACn` keys of the reviewer's JSON reply, in numeric order."""
    keys = [k for k in json_object(reply) if re.fullmatch(r"AC\d+", str(k))]
    return sorted(keys, key=lambda k: int(k[2:]))


def parse_ac_verdicts(reply: str, ids: list[str]) -> tuple[dict[str, bool], str]:
    """Read `{"AC1": true, ...}` from the reply; a missing, unreadable or vague answer counts as not met."""
    data = json_object(reply)
    verdicts = {}
    for ac in ids:
        value = data.get(ac)
        if isinstance(value, dict):  # {"AC1": {"met": true, ...}}
            value = value.get("met")
        verdicts[ac] = value is True or str(value).strip().lower() in TRUE_WORDS
    return verdicts, str(data.get("notes") or "").strip()[:NOTES_CHARS]


def parse_ac_evidence(reply: str, ids: list[str]) -> dict[str, str]:
    """What the reviewer said about each criterion: its "evidence", else the part of "notes" about it (all of the
    notes when they name no criterion). Criteria it said nothing about are left out."""
    data = json_object(reply)
    notes = str(data.get("notes") or "").strip()
    labels = list(AC_LABEL.finditer(notes))
    about: dict[str, list[str]] = {}
    for label, following in zip(labels, [*labels[1:], None]):
        part = notes[label.start():following.start() if following else len(notes)].strip()
        for ac in AC_ID.findall(label.group(0)):
            about.setdefault(ac, []).append(part)
    evidence = {}
    for ac in ids:
        value = data.get(ac)
        own = str(value.get("evidence") or value.get("notes") or "") if isinstance(value, dict) else ""
        text = own.strip() or " ".join(about.get(ac, [])) or ("" if labels else notes)
        if text:
            evidence[ac] = text[:NOTES_CHARS]
    return evidence


def _run_tests(run: RunV2, info: CodebaseInfo, result: AcceptResult) -> None:
    """The full test run, compared with Scout's baseline. Without a baseline the test command is tried again (the
    tasks may have fixed the setup): then every test must pass."""
    command = info.commands.get("test", "")
    if info.tests_available:
        gate = GateResult(ok=False)
        result.tests_ok, reason, output = check_tests(run, info, gate)
        result.passed, result.failed = parse_test_counts(output) or (0, 0)
        result.failing = gate.new_failures
        if result.tests_ok and result.failed:
            reason = "failing at the baseline too"
    elif command:
        suite = run_suite(run, command, "test-at-accept", GATE_ENV)
        if not suite.usable:
            result.tests_ok = False  # there are tests, and nothing was verified: never DONE
            result.tests_not_run = f"`{command}`: {suite.reason}"
            run.log.emit("decision", text=f"acceptance: tests still not runnable ({suite.reason}) → NOT RUN, "
                                          "the run cannot be DONE")
            return
        run.log.emit("decision", text="acceptance: the test command works now → using its result")
        result.tests_ok, output, reason = suite.ok, suite.output, "" if suite.ok else "no baseline to compare with"
        result.passed, result.failed, result.failing = suite.passed, suite.failed, sorted(suite.failing)
        if suite.ok:  # from here on (follow-up tasks) the gates can use the tests
            info.tests_available, info.baseline_passed = True, suite.passed
            run.save("codebase.json", info.to_json())
    else:
        result.tests_not_run = info.tests_problem or NO_TEST_COMMAND
        return
    result.test_summary = f"{result.passed} passed, {result.failed} failed" + (f" ({reason})" if reason else "")
    result.test_output = "" if result.tests_ok else output[-TEST_OUTPUT_CHARS:]
    run.log.emit("tests_result", ok=result.tests_ok, passed=result.passed, failed=result.failed,
                 timed_out="timed out" in reason)


def accept(run: RunV2, spec: str, info: CodebaseInfo, integration: str, default: str) -> AcceptResult:
    """Run the full tests and lint on the integration branch, then ask the reviewer about every AC."""
    run.log.emit("stage", name="accept")
    run.log.emit("station_started", station="accept", attempt=1)

    # --- 1. Full test run, compared with Scout's baseline ----------------------------------------
    result = AcceptResult(acs={}, tests_ok=True, lint_ok=True)
    _run_tests(run, info, result)

    # --- 2. Lint: may not be worse than at baseline ---------------------------------------------
    if info.lint_available and info.commands.get("lint"):
        lint = run_cmd(info.commands["lint"], run.repo, run.settings.timeouts.lint_s, GATE_ENV)
        result.lint_ok = lint.ok or not info.baseline_lint_ok

    # --- 3. The reviewer checks every acceptance criterion against the whole diff ----------------
    spec = label_acceptance_criteria(spec)
    ids = ac_ids(spec)
    # the factory works on the default branch itself: compare with where its work began, not with `default`
    base = factory_base(run.repo, run.base_sha or default)
    change = diff(run.repo, base, max_chars=DIFF_CHARS, skip="factory-logs")
    prompt = (f"## Spec\n{spec}\n\n## Tests\n{result.tests_text()}\n"
              f"## Lint\n{'ok' if result.lint_ok else 'worse than at baseline'}\n\n"
              f"## Criteria to judge\n{', '.join(ids) or '(none found)'}\n\n"
              f"## Diff (all of the factory's work: {base[:10]}..HEAD)\n```diff\n{change}\n```\n")
    try:
        reply = run.call("reviewer", "accept", SYSTEM, prompt)
    except Exception as error:  # the reviewer is down: report it honestly, Deliver still runs
        result.unavailable = True
        result.acs = {ac: False for ac in ids}
        result.notes = f"acceptance check unavailable: {type(error).__name__}"
        run.log.emit("decision", text=f"{result.notes} → every criterion counts as not met")
    else:
        if not ids and reply_ids(reply):
            ids = reply_ids(reply)
            run.log.emit("decision", text=f"the spec has no AC ids → using the reviewer's ids: {', '.join(ids)}")
        result.acs, result.notes = parse_ac_verdicts(reply, ids)
        result.evidence = parse_ac_evidence(reply, ids)

    table = "\n".join(f"| {ac} | {'yes' if met else 'NO'} | {cell(result.evidence.get(ac, ''))} |"
                      for ac, met in result.acs.items())
    run.save("acceptance.md", f"# Acceptance\n\nTests: {result.tests_text()}\n"
                              f"Lint ok: {result.lint_ok}\n\n| AC | Met | Evidence |\n| --- | --- | --- |\n{table}\n\n"
                              f"## Reviewer notes\n\n{result.notes or '(none)'}\n")
    run.log.emit("decision", text="acceptance: " + (", ".join(f"{ac} {'met' if met else 'NOT met'}"
                                                             for ac, met in result.acs.items()) or "no ACs found")
                                  + "; tests " + ("NOT RUN" if result.tests_not_run else "ok" if result.tests_ok else "FAILING"))
    run.log.emit("station_finished", station="accept",
                 status="passed" if result.tests_ok and result.acs and all(result.acs.values()) else "failed")
    return result

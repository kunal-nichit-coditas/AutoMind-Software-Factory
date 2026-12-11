"""Project standards: markdown files in `standards/` the factory knows and checks on its own.

Each file has a small front-matter block (see standards/README.md) and a guidance body.
Scout finds the applicable standards, the prompts carry their guidance, and the standards
gate (in gates.py) rejects a change that ADDS a violating dependency or text.
Everything here is deterministic and cheap: string matching, no model calls.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath

import config
from v2.repo import git

GUIDANCE_CHARS = 4000
MAX_SCAN_FILES = 400
MAX_SCAN_BYTES = 200_000
LINE_CHARS = 120
LIST_KEYS = ("applies_when_files", "applies_when_text", "violation_deps", "violation_text", "required_text")
MANIFEST_NAMES = ("package.json", "pyproject.toml", "go.mod", "pom.xml", "setup.py", "Pipfile")
MANIFEST_PATTERN = re.compile(r"(requirements.*\.txt|build\.gradle.*)$")
LOCKFILE = re.compile(r"(\.lock|-lock\.json|-lock\.yaml|\.min\.js|go\.sum)$")


@dataclass
class Standard:
    id: str
    title: str = ""
    applies_when_files: list[str] = field(default_factory=list)
    applies_when_text: list[str] = field(default_factory=list)
    violation_deps: list[str] = field(default_factory=list)
    violation_text: list[str] = field(default_factory=list)
    required_text: list[str] = field(default_factory=list)
    guidance: str = ""


@dataclass
class Violation:
    standard_id: str
    title: str
    path: str
    what: str  # the dependency name or text that is not allowed
    line: str  # the offending line, trimmed

    def message(self) -> str:
        return (f"Standards violation [{self.standard_id}] {self.title}: {self.path} adds `{self.what}` "
                f"({self.line}). Remove it and follow the standard (see 'Project standards' above).")


# ------------------------------------------------------------------ parsing and loading

def _parse_list(raw: str) -> list[str]:
    """`[a, "b, c", 'd']` -> ['a', 'b, c', 'd']."""
    inner = raw.strip()[1:-1] if raw.strip().endswith("]") else raw.strip()[1:]
    items = re.findall(r'"([^"]*)"|\'([^\']*)\'|([^,\s][^,]*)', inner)
    return [(dq or sq or bare).strip() for dq, sq, bare in items if (dq or sq or bare).strip()]


def _parse_value(raw: str) -> str:
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return raw


def parse_standard(text: str) -> Standard | None:
    """Parse one standard file; None when the front-matter block or its `id` is missing."""
    match = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", text.replace("\r\n", "\n"), re.S)
    if not match:
        return None
    meta: dict[str, object] = {}
    for line in match.group(1).splitlines():
        key, sep, raw = line.partition(":")
        if not sep or not key.strip() or line.lstrip().startswith("#"):
            continue
        key, raw = key.strip(), raw.strip()
        meta[key] = _parse_list(raw) if raw.startswith("[") else _parse_value(raw)
    if not meta.get("id"):
        return None
    lists = {k: meta[k] for k in LIST_KEYS if isinstance(meta.get(k), list)}
    return Standard(id=str(meta["id"]), title=str(meta.get("title") or meta["id"]),
                    guidance=match.group(2).strip()[:GUIDANCE_CHARS], **lists)


def standards_dir(settings) -> Path:
    """The standards folder: relative to the factory root (an absolute `dir` is used as it is)."""
    return config.ROOT / settings.standards.dir


def load_standards(folder: Path, log=None) -> list[Standard]:
    """Every valid standard in `folder`; a file that cannot be parsed is skipped with a decision."""
    found = []
    for path in sorted(Path(folder).glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        standard = parse_standard(path.read_text(encoding="utf-8", errors="replace"))
        if standard is None:
            if log is not None:
                log.emit("decision", text=f"standards: {path.name} has no valid front-matter (id) → skipped")
            continue
        found.append(standard)
    return found


def applicable_standards(info, settings, log=None) -> list[Standard]:
    """The standards Scout found applicable (`info.standards`), loaded; nothing when disabled."""
    if not settings.standards.enabled or not info.standards:
        return []
    by_id = {s.id: s for s in load_standards(standards_dir(settings), log)}
    return [by_id[i] for i in info.standards if i in by_id]


def guidance_section(standards: list[Standard]) -> str:
    """The prompt block for the applicable standards ('' when there are none)."""
    if not standards:
        return ""
    parts = [f"### {s.title} (`{s.id}`)\n{s.guidance}" for s in standards]
    return ("## Project standards (they apply to this codebase; follow them)\n\n" + "\n\n".join(parts))


def guidance_for(info, settings) -> str:
    return guidance_section(applicable_standards(info, settings))


# ------------------------------------------------------------------ scanning the repo

def _scannable(files: list[str]) -> list[str]:
    return [f for f in files if not f.startswith(".factory/") and not LOCKFILE.search(f)][:MAX_SCAN_FILES]


def _texts(repo: Path, files: list[str]):
    """(path, lower-case text) for each scannable text file (first 200 KB; binaries skipped)."""
    for path in _scannable(files):
        try:
            with open(Path(repo) / path, "rb") as handle:
                data = handle.read(MAX_SCAN_BYTES)
        except OSError:
            continue
        if b"\0" in data:
            continue
        yield path, data.decode("utf-8", errors="replace").lower()


def _glob_match(path: str, patterns: list[str]) -> bool:
    name = PurePosixPath(path).name
    return any(fnmatch(path, g) or fnmatch(name, g) for g in patterns)


def detect_applicable(standards: list[Standard], repo: Path, files: list[str], problem: str = "") -> list[str]:
    """Ids of the standards that apply: a file glob AND a text marker match, or the problem mentions a marker."""
    problem = problem.lower()
    mentioned = {s.id for s in standards if any(m.lower() in problem for m in s.applies_when_text)}
    pending = {s.id: s for s in standards if s.id not in mentioned
               and s.applies_when_text and any(_glob_match(f, s.applies_when_files) for f in files)}
    hit = set(mentioned)
    if pending:
        for path, text in _texts(repo, files):
            haystack = path.lower() + "\n" + text
            for sid, std in list(pending.items()):
                if any(m.lower() in haystack for m in std.applies_when_text):
                    hit.add(sid)
                    del pending[sid]
            if not pending:
                break
    return [s.id for s in standards if s.id in hit]


def mentions_marker(standards: list[Standard], text: str) -> list[str]:
    """Ids of the standards whose markers appear in `text` (used on the spec)."""
    text = text.lower()
    return [s.id for s in standards if any(m.lower() in text for m in s.applies_when_text)]


def is_manifest(path: str) -> bool:
    name = PurePosixPath(path).name
    return name in MANIFEST_NAMES or bool(MANIFEST_PATTERN.match(name))


def _dep_regex(dep: str) -> re.Pattern:
    """The dependency name as a token: not glued to a longer word on the left, nor (unless it ends in `/`) on the right."""
    tail = "" if not dep[-1].isalnum() else r"(?!\w)"
    return re.compile(r"(?<![\w.-])" + re.escape(dep) + tail, re.I)


def _line_violations(standards: list[Standard], path: str, line: str) -> list[Violation]:
    found = []
    for std in standards:
        what = ""
        if is_manifest(path):
            what = next((d for d in std.violation_deps if _dep_regex(d).search(line)), "")
        what = what or next((t for t in std.violation_text if t in line), "")
        if what:
            found.append(Violation(std.id, std.title, path, what, line.strip()[:LINE_CHARS]))
    return found


def _unique(violations: list[Violation]) -> list[Violation]:
    seen, kept = set(), []
    for v in violations:
        key = (v.standard_id, v.path, v.what)
        if key not in seen:
            seen.add(key)
            kept.append(v)
    return kept


def find_violations(standards: list[Standard], diff: str) -> list[Violation]:
    """Violations on the ADDED lines of a unified diff."""
    found, path = [], ""
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            path = ""
        elif line.startswith("+++ "):
            target = line[4:].strip()
            path = "" if target == "/dev/null" else re.sub(r"^b/", "", target)
        elif line.startswith("+") and path:
            found += _line_violations(standards, path, line[1:])
    return _unique(found)


def repo_violations(standards: list[Standard], repo: Path, files: list[str]) -> list[Violation]:
    """Violations already present in the repo (every line counts as added)."""
    found = []
    for path in _scannable(files):
        try:
            lines = (Path(repo) / path).read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            found += _line_violations(standards, path, line)
    return _unique(found)


def required_found(std: Standard, repo: Path, files: list[str]) -> dict[str, bool]:
    """required_text -> whether the repo contains it (informational, never a gate)."""
    missing = {r: False for r in std.required_text}
    for _, text in _texts(repo, files):
        for marker in missing:
            if marker.lower() in text:
                missing[marker] = True
        if all(missing.values()):
            break
    return missing


# ------------------------------------------------------------------ Scout and REPORT text

def _status_line(std: Standard, repo: Path, files: list[str], violations: list[Violation], label: str) -> str:
    mine = [v for v in violations if v.standard_id == std.id]
    bad = "; ".join(f"{v.path} uses `{v.what}`" for v in mine) or "none"
    required = required_found(std, repo, files)
    req = ", ".join(f"`{k}` {'found' if ok else 'NOT found'}" for k, ok in required.items()) or "none defined"
    return f"- `{std.id}` ({std.title}): {label}: {bad}. Required text: {req}."


def scout_section(standards: list[Standard], repo: Path, files: list[str]) -> str:
    """A `## Project standards` section for the codebase notes (baseline violations are reported, not blocked)."""
    if not standards:
        return ""
    violations = repo_violations(standards, repo, files)
    lines = [_status_line(s, repo, files, violations, "baseline violations (already present, not blocked)")
             for s in standards]
    return "## Project standards\n" + "\n".join(lines) + "\n"


def report_section(run) -> list[str]:
    """Lines for REPORT.md: which standards applied and whether the repo shows compliance signals."""
    lines = ["## Project standards", ""]
    path = run.factory_dir / "codebase.json"
    try:
        ids = json.loads(path.read_text(encoding="utf-8")).get("standards") or []
    except (OSError, ValueError):
        ids = []
    by_id = {s.id: s for s in load_standards(standards_dir(run.settings))}
    chosen = [by_id[i] for i in ids if i in by_id] if run.settings.standards.enabled else []
    if not chosen:
        return lines + ["- none applicable", ""]
    files = [f for f in git(["ls-files"], run.repo, check=False).splitlines() if f]
    violations = repo_violations(chosen, run.repo, files)
    return lines + [_status_line(s, run.repo, files, violations, "violations in the final repo") for s in chosen] + [""]

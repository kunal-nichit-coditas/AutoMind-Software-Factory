"""Project standards: markdown files in `standards/` the factory knows and checks on its own.

Each file has a small front-matter block (see standards/README.md) and a guidance body.
Scout finds the applicable standards, the prompts carry their guidance, and the standards
gate (in gates.py) rejects a change that ADDS a violating dependency or text.
Everything here is deterministic and cheap: string matching, no model calls.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch, fnmatchcase
from pathlib import Path, PurePosixPath

import config
from v2.repo import git

GUIDANCE_CHARS = 4000
TOTAL_GUIDANCE_CHARS = 6000  # across all applicable standards in one prompt
MAX_BASELINE_VIOLATIONS = 10
DEFAULT_MIN_MARKERS = 2  # distinct text markers needed (a problem/spec mention is enough on its own)
MAX_SCAN_FILES = 400
MAX_SCAN_BYTES = 200_000
LINE_CHARS = 120
LIST_KEYS = ("applies_when_files", "applies_when_text", "violation_deps", "violation_text", "required_text")
MANIFEST_NAMES = ("package.json", "pyproject.toml", "go.mod", "pom.xml", "setup.py", "Pipfile")
MANIFEST_PATTERN = re.compile(r"(requirements.*\.txt|build\.gradle.*)$")
SECRET_VALUE = re.compile(r"(\w*(?:key|secret|token)\w*\s*[=:]\s*)\S.*", re.I)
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
    min_text_markers: int = DEFAULT_MIN_MARKERS  # distinct applies_when_text markers the repo must contain
    guidance: str = ""


@dataclass
class Violation:
    standard_id: str
    title: str
    path: str
    what: str  # the dependency name or text that is not allowed
    line: str  # the offending line, trimmed, with anything after KEY=/SECRET=/TOKEN= redacted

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


def parse_standard(text: str, log=None, name: str = "") -> Standard | None:
    """Parse one standard file; None when the front-matter block or its `id` is missing.

    A list must sit on one line; a multi-line list is ignored (with a decision when `log` is given).
    """
    match = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)(.*)\Z", text.replace("\r\n", "\n"), re.S)
    if not match:
        return None
    meta: dict[str, object] = {}
    for line in match.group(1).splitlines():
        key, sep, raw = line.partition(":")
        if not sep or not key.strip() or line.lstrip().startswith("#"):
            continue
        key, raw = key.strip(), raw.strip()
        if raw.startswith("[") and not raw.endswith("]"):
            if log is not None:
                log.emit("decision", text=f"standards: {name or 'a file'}: list `{key}` must be on one line → ignored")
            continue
        meta[key] = _parse_list(raw) if raw.startswith("[") else _parse_value(raw)
    if not meta.get("id"):
        return None
    lists = {k: meta[k] for k in LIST_KEYS if isinstance(meta.get(k), list)}
    extra = {}
    if str(meta.get("min_text_markers", "")).isdigit():
        extra["min_text_markers"] = int(meta["min_text_markers"])
    return Standard(id=str(meta["id"]), title=str(meta.get("title") or meta["id"]), **extra,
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
        standard = parse_standard(path.read_text(encoding="utf-8", errors="replace"), log, path.name)
        if standard is None:
            if log is not None:
                log.emit("decision", text=f"standards: {path.name} has no valid front-matter (id) → skipped")
            continue
        found.append(standard)
    return found


_CACHE: dict[tuple, list[Standard]] = {}


def _fingerprint(path: Path) -> tuple:
    """(name, size, sha1 of the bytes): content-based, since file times are too coarse on Windows."""
    data = path.read_bytes()
    return (path.name, len(data), hashlib.sha1(data).hexdigest())


def _load_cached(folder: Path, log=None) -> list[Standard]:
    """load_standards, remembered while the folder's file contents are unchanged (prompts ask for them many times a run)."""
    folder = Path(folder)
    stamp = tuple(_fingerprint(p) for p in sorted(folder.glob("*.md"))) if folder.is_dir() else ()
    key = (str(folder.resolve()), stamp)
    if key not in _CACHE:
        _CACHE[key] = load_standards(folder, log)
    return _CACHE[key]


def applicable_standards(info, settings, log=None) -> list[Standard]:
    """The standards Scout found applicable (`info.standards`), loaded; nothing when disabled."""
    if not settings.standards.enabled or not info.standards:
        return []
    by_id = {s.id: s for s in _load_cached(standards_dir(settings), log)}
    return [by_id[i] for i in info.standards if i in by_id]


def _cut(text: str, limit: int, sid: str) -> str:
    """Cut at a line end to fit `limit`, marking where the full text is."""
    if len(text) <= limit:
        return text
    mark = f"\n… (see standards/{sid}.md)"
    head = text[:max(limit - len(mark), 0)]
    return (head.rsplit("\n", 1)[0] if "\n" in head else head).rstrip() + mark


def guidance_section(standards: list[Standard]) -> str:
    """The prompt block for the applicable standards ('' when there are none); 6000 chars in all."""
    if not standards:
        return ""
    share = TOTAL_GUIDANCE_CHARS // len(standards)
    parts = [f"### {s.title} (`{s.id}`)\n{_cut(s.guidance, share, s.id)}" for s in standards]
    return ("## Project standards (they apply to this codebase; follow them)\n\n" + "\n\n".join(parts))


def guidance_for(info, settings) -> str:
    """The standards block for a prompt, plus a note on any term the problem itself asked for."""
    text = guidance_section(applicable_standards(info, settings))
    advisory = getattr(info, "advisory", None) or {}
    if text and advisory:
        terms = ", ".join(f"`{t}` ({sid})" for sid, found in advisory.items() for t in found)
        text += ("\n\nRequested by the problem statement for this run, so advisory only (not a defect): " + terms)
    return text


def _term_text(term: str) -> str:
    """The plain text of a violation term: `auth0*` -> `auth0`, `@clerk/` -> `@clerk/`."""
    return term.replace("*", "").strip().lower()


def requested_terms(standards: list[Standard], text: str) -> dict[str, list[str]]:
    """standard id -> the violation terms (dependency names or texts) that `text` explicitly mentions."""
    lowered = text.lower()
    found = {}
    for std in standards:
        terms = [t for t in [*std.violation_deps, *std.violation_text]
                 if len(_term_text(t)) >= 3 and _term_text(t) in lowered]
        if terms:
            found[std.id] = terms
    return found


def enforced(standards: list[Standard], advisory: dict[str, list[str]]) -> list[Standard]:
    """The standards with this run's advisory terms removed (those are left to the review)."""
    if not advisory:
        return standards
    kept = []
    for std in standards:
        skip = set(advisory.get(std.id, []))
        kept.append(replace(std, violation_deps=[d for d in std.violation_deps if d not in skip],
                            violation_text=[t for t in std.violation_text if t not in skip]))
    return kept


# ------------------------------------------------------------------ scanning the repo

def _scannable(files: list[str]) -> list[str]:
    return [f for f in files if not f.startswith("factory-logs/") and not LOCKFILE.search(f)][:MAX_SCAN_FILES]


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


def _has_marker(marker: str, text: str) -> bool:
    """Whole-word, case-insensitive match (`auth` is not in `author`)."""
    return re.search(r"(?<!\w)" + re.escape(marker.lower()) + r"(?!\w)", text.lower()) is not None


def detect_applicable(standards: list[Standard], repo: Path, files: list[str], problem: str = "") -> list[str]:
    """Ids of the standards that apply.

    Either the problem mentions one of the markers, or a tracked file matches a file glob AND the repo's
    text contains at least `min_text_markers` distinct markers (default 2, so one stray word is not enough).
    """
    mentioned = {s.id for s in standards if any(_has_marker(m, problem) for m in s.applies_when_text)}
    pending = {s.id: s for s in standards if s.id not in mentioned
               and s.applies_when_text and any(_glob_match(f, s.applies_when_files) for f in files)}
    found: dict[str, set[str]] = {sid: set() for sid in pending}
    hit = set(mentioned)
    if pending:
        for path, text in _texts(repo, files):
            haystack = path.lower() + "\n" + text
            for sid, std in list(pending.items()):
                found[sid] |= {m for m in std.applies_when_text if m not in found[sid] and _has_marker(m, haystack)}
                if len(found[sid]) >= min(std.min_text_markers, len(std.applies_when_text)):
                    hit.add(sid)
                    del pending[sid]
            if not pending:
                break
    return [s.id for s in standards if s.id in hit]


def mentions_marker(standards: list[Standard], text: str) -> list[str]:
    """Ids of the standards whose markers appear in `text` (used on the spec)."""
    return [s.id for s in standards if any(_has_marker(m, text) for m in s.applies_when_text)]


def is_manifest(path: str) -> bool:
    name = PurePosixPath(path).name
    return name in MANIFEST_NAMES or bool(MANIFEST_PATTERN.match(name))


# ------------------------------------------------------------------ violations

def _dep_names(path: str, line: str) -> list[str]:
    """Dependency names declared on one manifest line (lower case); [] for anything that is not an entry.

    package.json: `"name": "version"` pairs (so keywords, descriptions and URLs do not count);
    pom.xml: artifactId; go.mod: the module path; gradle: parts of quoted `group:name:version`;
    requirements/pyproject/Pipfile/setup.py: the name at the start of the entry, `#` comments skipped.
    """
    file = PurePosixPath(path).name.lower()
    text = line.strip()
    if not text or text.startswith(("#", "//")):
        return []
    if file == "package.json":
        return [k.lower() for k in re.findall(r'"([^"\s]+)"\s*:\s*"[^"]*"', text)]
    if file == "pom.xml":
        return [m.lower() for m in re.findall(r"<artifactId>\s*([^<\s]+)\s*</artifactId>", text)]
    if file == "go.mod":
        words = re.sub(r"^require\s+", "", text).split()
        skip = ("module", "go", "toolchain", "replace", "exclude", "retract", "(", ")")
        return [words[0].lower()] if words and words[0] not in skip else []
    if file.startswith("build.gradle"):
        return [part.lower() for quoted in re.findall(r"[\"']([^\"']+)[\"']", text) for part in quoted.split(":")]
    if text.startswith("-"):
        return []
    match = re.match(r"[\"']?([A-Za-z0-9][A-Za-z0-9_.\-]*)", text)
    return [re.sub(r"[_.]+", "-", match.group(1)).lower()] if match else []


def _dep_hit(std: Standard, name: str) -> str:
    """The violation_deps entry that `name` matches: exact, `prefix/` for scoped packages, or a `*` wildcard."""
    for dep in std.violation_deps:
        pattern = dep.lower()
        if (fnmatchcase(name, pattern) if "*" in pattern
                else name.startswith(pattern) if pattern.endswith("/") else name == pattern):
            return dep
    return ""


def _redact(line: str) -> str:
    """Hide whatever follows `KEY=`, `SECRET=` or `TOKEN=` (also `:`), so a gate message never echoes a secret."""
    return SECRET_VALUE.sub(lambda m: m.group(1) + "[redacted]", line)


def _file_violations(standards: list[Standard], path: str, added: list[str], removed: list[str]) -> list[Violation]:
    """Violations on the added lines of one file; an entry that was already there (re-indented, new comma,
    version bump) does not count as added."""
    manifest = is_manifest(path)
    removed_names = {n for line in removed for n in _dep_names(path, line)} if manifest else set()
    removed_text = {line.strip().rstrip(",") for line in removed}
    found = []
    for line in added:
        names = [n for n in _dep_names(path, line) if n not in removed_names] if manifest else []
        unchanged = line.strip().rstrip(",") in removed_text
        for std in standards:
            what = next((n for n in names if _dep_hit(std, n)), "")  # the dependency as written
            if not what and not unchanged:
                what = next((t for t in std.violation_text if t in line), "")
            if what:
                found.append(Violation(std.id, std.title, path, what, _redact(line.strip()[:LINE_CHARS])))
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
    """Violations a unified diff ADDS (added lines whose dependency or text was not already removed/kept)."""
    per_file: dict[str, tuple[list[str], list[str]]] = {}
    path = ""
    for line in diff.splitlines():
        if line.startswith("diff --git"):
            path = ""
        elif line.startswith("+++ "):
            target = line[4:].strip()
            path = "" if target == "/dev/null" else re.sub(r"^b/", "", target)
            if path:
                per_file.setdefault(path, ([], []))
        elif path and line.startswith("+"):
            per_file[path][0].append(line[1:])
        elif path and line.startswith("-"):
            per_file[path][1].append(line[1:])
    found = []
    for file, (added, removed) in per_file.items():
        found += _file_violations(standards, file, added, removed)
    return _unique(found)


def repo_violations(standards: list[Standard], repo: Path, files: list[str],
                    limit: int = MAX_BASELINE_VIOLATIONS) -> list[Violation]:
    """Violations already present in the repo (every line counts as added); at most `limit` entries."""
    found: list[Violation] = []
    for path in _scannable(files):
        try:
            with open(Path(repo) / path, "rb") as handle:
                data = handle.read(MAX_SCAN_BYTES)
        except OSError:
            continue
        if b"\0" in data:
            continue
        found = _unique(found + _file_violations(standards, path, data.decode("utf-8", errors="replace").splitlines(), []))
        if len(found) >= limit:
            break
    return found[:limit]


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

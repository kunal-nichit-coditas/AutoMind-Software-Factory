# Project standards

Markdown files here describe rules every generated change must follow (for a company: login through the company SSO provider, UI
from Company UI). The factory reads them from this folder (override with `[standards] dir` in `factory.toml`,
relative to the factory root; `enabled = false` switches them off).

## File format
A small front-matter block between `---` lines, then guidance in markdown (first 4000 characters are used).
Keys are `key: value` or `key: [a, "b c"]` (quoted or bare strings). No YAML library is involved.

| Key | Meaning |
| --- | --- |
| `id`, `title` | name of the standard (`id` is required) |
| `applies_when_files` | file globs; some tracked file must match |
| `applies_when_text` | markers (case-insensitive); some tracked text file (or the problem/spec) must contain one |
| `min_text_markers` | distinct text markers the repo must contain (default 2; a problem/spec mention is always enough) |
| `violation_deps` | dependency names a task may not ADD to a manifest (package.json, requirements*.txt, pyproject, go.mod, pom.xml). Exact name; `@scope/` matches a prefix; `name*` is a wildcard. Only real dependency entries count, and an entry already there (version bump, new comma) is not an addition |
| `violation_text` | strings a task may not ADD to any file |
| `required_text` | informational only: REPORT.md says whether the repo contains it (never a gate) |

A standard applies when a file glob matches AND enough distinct whole-word markers are found, or when the problem/spec mentions a marker. Lists must fit on one line.

Note: package.json is parsed per line (`"name": "version"` pairs), so a banned name used as a key outside the dependency blocks also matches. This is rare and deliberate.
Files without a valid front-matter block are skipped (a decision is logged).

## How the factory uses them
1. Scout detects applicable standards (saved in `factory-logs/codebase.json`) and notes violations already in the baseline.
2. Spec, Plan, the coder's instructions and the reviewer prompt include the guidance of applicable standards only.
3. The standards gate (after lint and tests) fails a task that adds a violating dependency or text; the message
   is fed back to the coder like any gate failure.
4. REPORT.md lists the applicable standards and whether their `required_text` appears.

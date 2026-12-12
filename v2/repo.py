"""Git and GitHub helpers for the v2 factory.

Everything shells out to `git` / `gh` with list arguments (never a shell),
a timeout, and UTF-8 output. Failures raise `GitError` carrying the command
and the tail of stderr (no secrets are ever on these command lines).
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

GIT_TIMEOUT = 120
GH_TIMEOUT = 120
CLONE_TIMEOUT = 600
STAGE_CHUNK = 100  # paths per `git add` call (Windows limits the command-line length)
TRAILER = "Co-Authored-By: AutoMind Factory <automind@localhost>"
# Every factory commit carries the factory's own git name (never the person running it).
FACTORY_IDENTITY = ["-c", "user.name=AutoMind Factory", "-c", "user.email=automind@localhost"]
FALLBACK_IDENTITY = FACTORY_IDENTITY  # old name, kept for callers


class GitError(RuntimeError):
    """A git or gh command failed (or timed out)."""


def _run(cmd: list[str], cwd: Path | None, timeout: int) -> subprocess.CompletedProcess:
    """Run one command; the single place subprocesses are started (patch in tests)."""
    try:
        return subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, shell=False,
            stdin=subprocess.DEVNULL, env=_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"`{' '.join(cmd)}` timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise GitError(f"`{cmd[0]}` is not installed or not on PATH") from exc


def _env() -> dict[str, str]:
    """Environment that never waits for a terminal prompt."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1"}


def _checked(cmd: list[str], cwd: Path | None, timeout: int, check: bool) -> str:
    proc = _run(cmd, cwd, timeout)
    if check and proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise GitError(f"`{' '.join(cmd)}` failed ({proc.returncode}): {tail}")
    return (proc.stdout or "").strip()


def git(args: list[str], cwd: Path, check: bool = True) -> str:
    """Run `git <args>` in cwd and return stripped stdout."""
    return _checked(["git", *args], Path(cwd), GIT_TIMEOUT, check)


# --- workspace -------------------------------------------------------------

def _repo_name(url: str) -> str:
    return re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1])


def prepare_workspace(repo: str, fork: bool, workspaces_dir: Path) -> Path:
    """Return a working clone: a local repo is used in place, a URL is cloned/forked."""
    local = Path(repo)
    if local.is_dir():
        if git(["rev-parse", "--git-dir"], local, check=False) == "":
            raise GitError(f"{local} is not a git repository")
        return local.resolve()
    workspaces_dir = Path(workspaces_dir)
    workspaces_dir.mkdir(parents=True, exist_ok=True)
    dest = workspaces_dir / _repo_name(repo)
    if dest.exists():
        return dest
    if repo.startswith("-"):  # never let a repo argument be read as an option
        raise GitError(f"not a repo URL or path: {repo}")
    if fork:  # (gh passes arguments after `--` on to git clone, so the check above guards gh)
        _checked(["gh", "repo", "fork", repo, "--clone=true"], workspaces_dir, CLONE_TIMEOUT, True)
    else:
        _checked(["git", "clone", "--", repo, str(dest)], workspaces_dir, CLONE_TIMEOUT, True)
    return dest


# --- local git -------------------------------------------------------------

def current_branch(repo: Path) -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"], repo)


def default_branch(repo: Path) -> str:
    """Origin's default branch if known, else the current branch."""
    ref = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo, check=False)
    return ref.removeprefix("origin/") if ref else current_branch(repo)


def start_branch(repo: Path, name: str, base: str) -> None:
    """Create (or reset) branch `name` from `base` and check it out."""
    git(["checkout", "-B", name, base], repo)


def commit_all(repo: Path, message: str, exclude: list[str] | None = None) -> str | None:
    """Stage everything (never `.env`, nor the `exclude` paths) and commit; None if there was nothing to commit."""
    _stage(repo, exclude)
    if not git(["diff", "--cached", "--name-only"], repo):
        return None
    if TRAILER not in message:
        message = f"{message.rstrip()}\n\n{TRAILER}"
    identity = FACTORY_IDENTITY
    git([*identity, "commit", "-m", message], repo)
    return git(["rev-parse", "HEAD"], repo)


def commit_paths(repo: Path, paths: list[str], message: str, force: list[str] | None = None) -> str | None:
    """Commit only changes under `paths` (ignored and `.env` files stay out), plus `force` paths even when
    ignored; None if nothing changed."""
    _stage(repo, only=paths)
    if force:
        git(["add", "-f", "--", *force], repo)
    if not git(["diff", "--cached", "--name-only"], repo):
        return None
    if TRAILER not in message:
        message = f"{message.rstrip()}\n\n{TRAILER}"
    identity = FACTORY_IDENTITY
    git([*identity, "commit", "-m", message], repo)
    return git(["rev-parse", "HEAD"], repo)


def tracked_files(repo: Path, ref: str) -> list[str]:
    """Every file path in commit `ref`."""
    out = git(["-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", ref], repo)
    return [line for line in out.splitlines() if line]


def is_env_file(path: str) -> bool:
    """Secrets files, at any depth: `.env`, `.env.local`, `sub/.env.prod`, ..."""
    name = path.rsplit("/", 1)[-1]
    return name == ".env" or name.startswith(".env.")


def _pending_paths(repo: Path) -> list[str]:
    """Every changed or new (not ignored) path in the working tree; both names of a rename."""
    proc = _run(["git", "-c", "core.quotepath=false", "status", "--porcelain", "-uall", "-z"], Path(repo), GIT_TIMEOUT)
    if proc.returncode != 0:
        raise GitError(f"`git status` failed: {(proc.stderr or '').strip()[-800:]}")
    entries = (proc.stdout or "").split("\0")
    paths, i = [], 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if status == "D ":  # deletion already staged (e.g. `git rm --cached` of a now-ignored log): nothing to add
            continue
        paths.append(path)
        if "R" in status or "C" in status:  # -z puts the original name in the next entry
            if i < len(entries) and entries[i]:
                paths.append(entries[i])
            i += 1
    return paths


def _stage(repo: Path, exclude: list[str] | None = None, only: list[str] | None = None) -> None:
    """Stage every change (or only those under `only`) except secrets files and the `exclude` paths.

    Those are never staged at all, so their content never reaches `.git/objects`.
    """
    excluded = [e.rstrip("/") for e in exclude or []]
    included = [o.rstrip("/") for o in only] if only is not None else None

    def under(path: str, folders: list[str]) -> bool:
        return any(path == f or path.startswith(f + "/") for f in folders)

    def wanted(path: str) -> bool:
        return (not is_env_file(path) and not under(path, excluded)
                and (included is None or under(path, included)))

    paths = [p for p in _pending_paths(repo) if wanted(p)]
    present = [p for p in paths if (Path(repo) / p).exists()]
    gone = [p for p in paths if p not in present]  # deleted files: stage the deletion
    for start in range(0, len(present), STAGE_CHUNK):
        git(["--literal-pathspecs", "add", "-A", "--", *present[start:start + STAGE_CHUNK]], repo)
    for start in range(0, len(gone), STAGE_CHUNK):
        git(["--literal-pathspecs", "rm", "-r", "-q", "--cached", "--ignore-unmatch", "--",
             *gone[start:start + STAGE_CHUNK]], repo)


def changed_files(repo: Path, base: str) -> list[str]:
    """Files changed on HEAD since it diverged from `base`."""
    out = git(["-c", "core.quotepath=false", "diff", "--name-only", f"{base}...HEAD"], repo)
    return [line for line in out.splitlines() if line]


def diff(repo: Path, base: str, max_chars: int = 60000, skip: str | None = None) -> str:
    """Unified diff of HEAD against `base` (without the `skip` folder), truncated to max_chars."""
    only = ["--", ".", f":(exclude){skip}"] if skip else []
    text = git(["diff", f"{base}...HEAD", *only], repo)
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [diff truncated]"
    return text


def factory_base(repo: Path, fallback: str) -> str:
    """The commit the factory's work started from: the parent of the oldest commit made under the factory's
    git name on this branch (so a rerun still sees earlier runs' work), else `fallback`."""
    name = FACTORY_IDENTITY[1].split("=", 1)[1]
    first = git(["log", "--reverse", "--format=%H", f"--author={name}", "HEAD"], repo, check=False).splitlines()
    if first:
        parent = git(["rev-parse", "-q", "--verify", f"{first[0]}^"], repo, check=False)
        if parent:
            return parent
    return fallback


def commit_count(repo: Path, base: str) -> int:
    return int(git(["rev-list", "--count", f"{base}..HEAD"], repo))


def merge_local(repo: Path, branch: str, into: str, message: str) -> str:
    """Merge `branch` into `into` with a merge commit; returns the new HEAD sha."""
    git(["checkout", into], repo)
    identity = FACTORY_IDENTITY
    try:
        git([*identity, "merge", "--no-ff", "-m", f"{message}\n\n{TRAILER}", branch], repo)
    except GitError:
        git(["merge", "--abort"], repo, check=False)
        raise
    return git(["rev-parse", "HEAD"], repo)


def revert_paths(repo: Path, base: str, paths: list[str]) -> None:
    """Restore `paths` to their state in `base` (delete them if `base` lacks them).

    Changes are left in the working tree and index; the caller commits.
    """
    root = Path(repo).resolve()
    for path in paths:
        if not (root / path).resolve().is_relative_to(root):
            raise GitError(f"refusing to revert path outside the repo: {path}")
    for path in paths:
        in_base = _run(["git", "cat-file", "-e", f"{base}:{path}"], repo, GIT_TIMEOUT).returncode == 0
        if in_base:
            git(["checkout", base, "--", path], repo)
        else:
            git(["rm", "-rf", "--ignore-unmatch", "--", path], repo)
            target = Path(repo) / path
            if target.is_file():
                target.unlink()


def exclude_locally(repo: Path, patterns: list[str]) -> None:
    """Add patterns to `.git/info/exclude` (this clone only, never committed)."""
    exclude = Path(git(["rev-parse", "--git-path", "info/exclude"], repo))
    exclude = exclude if exclude.is_absolute() else Path(repo) / exclude
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    missing = [p for p in patterns if p not in text.splitlines()]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        if text and not text.endswith("\n"):
            text += "\n"
        exclude.write_text(text + "\n".join(missing) + "\n", encoding="utf-8", newline="\n")


def working_change(repo: Path, base: str, max_chars: int = 60000, skip: str = "factory-logs") -> tuple[list[str], str]:
    """Stage the uncommitted work (never `.env`) and return (files, diff) against `base`, without `skip`."""
    _stage(repo)
    only = ["--", ".", f":(exclude){skip}"]
    names = git(["-c", "core.quotepath=false", "diff", "--cached", "--name-only", base, *only], repo)
    text = git(["diff", "--cached", base, *only], repo)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n... [diff truncated]"
    return [line for line in names.splitlines() if line], text


def clean_worktree(repo: Path, keep: str = "factory-logs") -> None:
    """Throw away every uncommitted change (like reset --hard + clean -fd) except under `keep`."""
    others = ["--", ".", f":(exclude){keep}"]
    git(["reset", "-q", "HEAD", *others], repo, check=False)  # unstage (may be a no-op)
    git(["checkout", "HEAD", *others], repo)
    git(["clean", "-fdq", *others], repo)


# --- GitHub ----------------------------------------------------------------

def _origin_url(repo: Path) -> str:
    return git(["remote", "get-url", "origin"], repo, check=False)


def _slug(repo: Path) -> str:
    """`owner/name` of origin, so PRs target the fork rather than its upstream."""
    match = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", _origin_url(repo))
    return match.group(1) if match else ""


class GitHub:
    """Thin wrapper over the `gh` CLI for the PR trail."""

    last_error = ""

    def available(self, repo: Path) -> bool:
        """True when origin is on github.com and `gh` is authenticated."""
        try:
            if "github.com" not in _origin_url(repo):
                return False
            return _run(["gh", "auth", "status"], Path(repo), GH_TIMEOUT).returncode == 0
        except GitError:
            return False

    def push(self, repo: Path, branch: str) -> None:
        git(["push", "-u", "origin", branch], repo)

    def open_pr(self, repo: Path, head: str, base: str, title: str, body: str) -> str:
        """Open a PR on origin and return its URL."""
        with body_file(body) as body_path:
            out = self._gh(repo, ["pr", "create", "--head", head, "--base", base,
                                  "--title", title, "--body-file", body_path])
        return out.splitlines()[-1].strip()

    def merge_pr(self, repo: Path, url: str) -> bool:
        """Merge the PR; False if GitHub blocks it (checks, reviews, conflicts)."""
        try:
            self._gh(repo, ["pr", "merge", url, "--merge"], with_repo=False)
            self.last_error = ""
            return True
        except GitError as exc:
            self.last_error = str(exc)  # why it was blocked, for the caller's decision log
            return False

    def comment(self, repo: Path, url: str, body: str) -> None:
        with body_file(body) as body_path:
            self._gh(repo, ["pr", "comment", url, "--body-file", body_path], with_repo=False)

    def _gh(self, repo: Path, args: list[str], with_repo: bool = True) -> str:
        slug = _slug(repo) if with_repo else ""
        extra = ["--repo", slug] if slug else []
        return _checked(["gh", *args, *extra], Path(repo), GH_TIMEOUT, True)


@contextmanager
def body_file(text: str):
    """Write text to a temp file, yield its path, delete it afterwards."""
    handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                         encoding="utf-8", newline="\n")
    try:
        handle.write(text)
        handle.close()
        yield handle.name
    finally:
        handle.close()
        Path(handle.name).unlink(missing_ok=True)


def integrate(repo: Path, branch: str, into: str, title: str, body: str,
              github: GitHub | None) -> dict:
    """Bring `branch` into `into`: via a PR when GitHub is usable, else a local merge.

    Returns {mode, pr_url, merged, sha, pr_open[, error]}. If the PR cannot be merged it
    stays open and we merge locally (pr_open=True); if any gh/push step fails we merge
    locally with mode 'local-fallback' so the run continues.
    """
    if github is None or not github.available(repo):
        sha = merge_local(repo, branch, into, title)
        result = {"mode": "local", "pr_url": None, "merged": True, "sha": sha, "pr_open": False}
        if _origin_url(repo):  # publish right away: the last commit on the remote main is what counts
            try:
                _checked(["git", "push", "origin", into], Path(repo), GH_TIMEOUT, True)
            except GitError as exc:
                result["error"] = f"push failed: {str(exc)[-200:]}"
        return result

    try:
        github.push(repo, into)  # the PR base must exist on origin
        github.push(repo, branch)
        pr_url = github.open_pr(repo, branch, into, title, body)
        merged = github.merge_pr(repo, pr_url)
    except GitError as exc:
        sha = merge_local(repo, branch, into, title)
        return {"mode": "local-fallback", "pr_url": None, "merged": True, "sha": sha,
                "pr_open": False, "error": str(exc)[-300:]}

    if merged:
        git(["checkout", into], repo)
        if _origin_url(repo):
            git(["pull", "--ff-only", "origin", into], repo)
        sha = git(["rev-parse", "HEAD"], repo)
        return {"mode": "pr", "pr_url": pr_url, "merged": True, "sha": sha, "pr_open": False}

    sha = merge_local(repo, branch, into, title)
    return {"mode": "pr", "pr_url": pr_url, "merged": False, "sha": sha, "pr_open": True,
            "error": getattr(github, "last_error", "")[-300:]}

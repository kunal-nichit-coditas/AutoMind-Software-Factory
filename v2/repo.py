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
from pathlib import Path

GIT_TIMEOUT = 120
GH_TIMEOUT = 120
CLONE_TIMEOUT = 600
TRAILER = "Co-Authored-By: AutoMind Factory <automind@localhost>"
FALLBACK_IDENTITY = ["-c", "user.name=AutoMind Factory", "-c", "user.email=automind@localhost"]


class GitError(RuntimeError):
    """A git or gh command failed (or timed out)."""


def _run(cmd: list[str], cwd: Path | None, timeout: int) -> subprocess.CompletedProcess:
    """Run one command; the single place subprocesses are started (patch in tests)."""
    try:
        return subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, shell=False,
            env=_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"`{' '.join(cmd)}` timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise GitError(f"`{cmd[0]}` is not installed or not on PATH") from exc


def _env() -> dict[str, str]:
    """Environment that never waits for a terminal prompt."""
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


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
    if fork:
        _checked(["gh", "repo", "fork", repo, "--clone=true"], workspaces_dir, CLONE_TIMEOUT, True)
    else:
        _checked(["git", "clone", repo, str(dest)], workspaces_dir, CLONE_TIMEOUT, True)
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


def commit_all(repo: Path, message: str) -> str | None:
    """Stage everything (never `.env`) and commit; None if there was nothing to commit."""
    git(["add", "-A", "--", ".", ":(exclude).env"], repo)
    if not git(["diff", "--cached", "--name-only"], repo):
        return None
    if TRAILER not in message:
        message = f"{message.rstrip()}\n\n{TRAILER}"
    identity = [] if git(["config", "user.email"], repo, check=False) else FALLBACK_IDENTITY
    git([*identity, "commit", "-m", message], repo)
    return git(["rev-parse", "HEAD"], repo)


def changed_files(repo: Path, base: str) -> list[str]:
    """Files changed on HEAD since it diverged from `base`."""
    out = git(["diff", "--name-only", f"{base}...HEAD"], repo)
    return [line for line in out.splitlines() if line]


def diff(repo: Path, base: str, max_chars: int = 60000) -> str:
    """Unified diff of HEAD against `base`, truncated to max_chars."""
    text = git(["diff", f"{base}...HEAD"], repo)
    if len(text) > max_chars:
        return text[:max_chars] + "\n... [diff truncated]"
    return text


def commit_count(repo: Path, base: str) -> int:
    return int(git(["rev-list", "--count", f"{base}..HEAD"], repo))


def merge_local(repo: Path, branch: str, into: str, message: str) -> str:
    """Merge `branch` into `into` with a merge commit; returns the new HEAD sha."""
    git(["checkout", into], repo)
    identity = [] if git(["config", "user.email"], repo, check=False) else FALLBACK_IDENTITY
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
    for path in paths:
        in_base = _run(["git", "cat-file", "-e", f"{base}:{path}"], repo, GIT_TIMEOUT).returncode == 0
        if in_base:
            git(["checkout", base, "--", path], repo)
        else:
            git(["rm", "-rf", "--ignore-unmatch", "--", path], repo)
            target = Path(repo) / path
            if target.is_file():
                target.unlink()


# --- GitHub ----------------------------------------------------------------

def _origin_url(repo: Path) -> str:
    return git(["remote", "get-url", "origin"], repo, check=False)


def _slug(repo: Path) -> str:
    """`owner/name` of origin, so PRs target the fork rather than its upstream."""
    match = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", _origin_url(repo))
    return match.group(1) if match else ""


class GitHub:
    """Thin wrapper over the `gh` CLI for the PR trail."""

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
        with _body_file(body) as body_path:
            out = self._gh(repo, ["pr", "create", "--head", head, "--base", base,
                                  "--title", title, "--body-file", body_path])
        return out.splitlines()[-1].strip()

    def merge_pr(self, repo: Path, url: str) -> bool:
        """Merge the PR; False if GitHub blocks it (checks, reviews, conflicts)."""
        try:
            self._gh(repo, ["pr", "merge", url, "--merge"], with_repo=False)
            return True
        except GitError:
            return False

    def comment(self, repo: Path, url: str, body: str) -> None:
        with _body_file(body) as body_path:
            self._gh(repo, ["pr", "comment", url, "--body-file", body_path], with_repo=False)

    def _gh(self, repo: Path, args: list[str], with_repo: bool = True) -> str:
        slug = _slug(repo) if with_repo else ""
        extra = ["--repo", slug] if slug else []
        return _checked(["gh", *args, *extra], Path(repo), GH_TIMEOUT, True)


class _body_file:
    """Context manager: write text to a temp file, yield its path, delete it."""

    def __init__(self, text: str):
        self._text = text

    def __enter__(self) -> str:
        handle = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False,
                                             encoding="utf-8", newline="\n")
        handle.write(self._text)
        handle.close()
        self._path = handle.name
        return self._path

    def __exit__(self, *exc) -> None:
        Path(self._path).unlink(missing_ok=True)


def integrate(repo: Path, branch: str, into: str, title: str, body: str,
              github: GitHub | None) -> dict:
    """Bring `branch` into `into`: via a PR when GitHub is usable, else a local merge.

    Returns {mode, pr_url, merged, sha, pr_open}. If the PR cannot be merged it
    stays open and we merge locally so the run can continue (pr_open=True).
    """
    if github is None or not github.available(repo):
        sha = merge_local(repo, branch, into, title)
        return {"mode": "local", "pr_url": None, "merged": True, "sha": sha, "pr_open": False}

    github.push(repo, branch)
    pr_url = github.open_pr(repo, branch, into, title, body)
    if github.merge_pr(repo, pr_url):
        git(["checkout", into], repo)
        if _origin_url(repo):
            git(["pull", "--ff-only", "origin", into], repo)
        sha = git(["rev-parse", "HEAD"], repo)
        return {"mode": "pr", "pr_url": pr_url, "merged": True, "sha": sha, "pr_open": False}

    sha = merge_local(repo, branch, into, title)
    return {"mode": "pr", "pr_url": pr_url, "merged": False, "sha": sha, "pr_open": True}

"""Git and GitHub helpers for the v2 factory.

Everything shells out to `git` / `gh` with list arguments (never a shell),
a timeout, and UTF-8 output. Failures raise `GitError` carrying the command
and the tail of stderr (no secrets are ever on these command lines).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

GIT_TIMEOUT = 120
GH_TIMEOUT = 120
CLONE_TIMEOUT = 600
CHECKS_GRACE_S = 60  # how long CI may take to register its first check when the branch has workflows
NO_WORKFLOWS_GRACE_S = 5  # ... and when it has none (an external CI app may still report)
CHECKS_SETTLE_S = 60  # after a first failure, wait this long for the rest: logs exist only once the run is over
CHECKS_MAX_ERRORS = 5  # unreadable answers in a row before giving up on the checks
FAILURE_LOG_CHARS = 2000
STAGE_CHUNK = 100  # paths per `git add` call (Windows limits the command-line length)
TRAILER = "Co-Authored-By: AutoMind Factory <automind@localhost>"
# Every factory commit carries the factory's own git name (never the person running it).
FACTORY_IDENTITY = ["-c", "user.name=AutoMind Factory", "-c", "user.email=automind@localhost"]
FALLBACK_IDENTITY = FACTORY_IDENTITY  # old name, kept for callers


class GitError(RuntimeError):
    """A git or gh command failed (or timed out)."""


class ChecksFailed(GitError):
    """CI failed on the pull request: nothing was merged and the PR was closed."""

    def __init__(self, checks: list[str], log: str = "", pr_url: str | None = None):
        self.checks, self.log, self.pr_url = checks, log, pr_url
        message = f"CI checks failed: {', '.join(checks) or 'unknown'} ({pr_url})"
        super().__init__(f"{message}\n{log}" if log else message)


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
    """The commit the factory's work started from: the parent of the factory's oldest commit on this branch
    (so a rerun still sees earlier runs' work), else `fallback`.

    A factory commit has the factory as author, or as co-author when GitHub squash-merged its PR (GitHub
    makes the account that merged the author).
    """
    name = FACTORY_IDENTITY[1].split("=", 1)[1]
    people = "%an %(trailers:key=Co-Authored-By,valueonly,separator=%x2C)"
    log = git(["log", "--reverse", "--topo-order", f"--format=%H {people}", "HEAD"], repo, check=False)
    first = next((line.split()[0] for line in log.splitlines() if name in line), None)
    if first:
        parent = git(["rev-parse", "-q", "--verify", f"{first}^"], repo, check=False)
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


def squash_local(repo: Path, branch: str, into: str, message: str) -> str:
    """Bring `branch` into `into` as one commit (none if it changes nothing); returns the new HEAD sha."""
    git(["checkout", into], repo)
    try:
        git(["merge", "--squash", "--ff", branch], repo)  # --ff: a `merge.ff` setting may forbid --squash
        if git(["diff", "--cached", "--name-only"], repo):
            git([*FACTORY_IDENTITY, "commit", "-m", f"{message}\n\n{TRAILER}"], repo)
    except GitError:
        git(["reset", "--merge"], repo, check=False)  # a squash leaves no MERGE_HEAD, so `merge --abort` fails
        raise
    return git(["rev-parse", "HEAD"], repo)


def _merge(repo: Path, branch: str, into: str, message: str, squash: bool) -> str:
    return (squash_local if squash else merge_local)(repo, branch, into, message)


def _push_target(repo: Path, into: str) -> str:
    """Push the checked-out `into`; returns the error, or "". Never forces.

    When origin has newer commits, replays the local ones on top of them and tries once more.
    """
    push = ["git", "-c", "advice.pushUpdateRejected=false", "push", "origin", into]  # no hints: keep the reason
    try:
        _checked(push, Path(repo), GH_TIMEOUT, True)
        return ""
    except GitError as exc:
        error = f"push failed: {str(exc)[-300:]}"
        if not re.search(r"\[rejected\].*\((fetch first|non-fast-forward)\)", str(exc)):
            return error
    try:
        git(["fetch", "origin", into], repo)
        git([*FACTORY_IDENTITY, "rebase", "--rebase-merges", "FETCH_HEAD"], repo)
    except GitError as exc:
        git(["rebase", "--abort"], repo, check=False)
        return f"{error}; sync with origin failed: {str(exc)[-300:]}"
    try:
        _checked(push, Path(repo), GH_TIMEOUT, True)
        return ""
    except GitError as exc:
        return f"push failed after a sync with origin: {str(exc)[-300:]}"


def _delete_remote_branch(repo: Path, branch: str, into: str) -> None:
    """Delete a merged branch on origin (best effort); never the target or the default branch."""
    if not _origin_url(repo) or branch in (into, default_branch(repo)):
        return
    try:
        git(["push", "origin", "--delete", branch], repo, check=False)
    except GitError:  # a timeout; GitHub may also have deleted it already
        pass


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

    def __init__(self, sleep=time.sleep, clock=time.monotonic):
        self._sleep, self._clock = sleep, clock
        self.failed_checks: list[dict] = []  # set by wait_for_checks: gh's name, state, bucket, link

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

    def merge_pr(self, repo: Path, url: str, squash: bool = False, subject: str = "") -> bool:
        """Merge the PR; False if GitHub blocks it (checks, reviews, conflicts)."""
        how = ["--squash", "--subject", subject, "--body", TRAILER] if squash else ["--merge"]
        try:
            self._gh(repo, ["pr", "merge", url, *how], with_repo=False)
            self.last_error = ""
            return True
        except GitError as exc:
            self.last_error = str(exc)  # why it was blocked, for the caller's decision log
            return False

    def wait_for_checks(self, repo: Path, url: str, timeout_s: float, poll_s: float = 10,
                        branch: str = "HEAD") -> str:
        """Wait for the PR's CI: "passed", "failed", "none" (no checks) or "timeout" (still running, or unreadable).

        Checks register a few seconds after the PR opens, so "none" is only believed after a grace period:
        longer when `branch` has GitHub workflows. A pass must be seen twice, as a job that needs another
        one registers late. With timeout_s=0 it looks once.
        """
        self.failed_checks = []
        workflows = git(["ls-tree", "--name-only", branch, ".github/workflows/"], repo, check=False)
        grace = min(timeout_s, CHECKS_GRACE_S if workflows else NO_WORKFLOWS_GRACE_S)
        start, errors, passed_before, failed_at = self._clock(), 0, None, None
        while True:
            checks = self._checks(repo, url)
            elapsed = self._clock() - start
            left, pause = timeout_s - elapsed, poll_s
            errors = errors + 1 if checks is None else 0
            if errors >= CHECKS_MAX_ERRORS:
                return "timeout"
            pending = [c for c in checks or [] if c.get("bucket") == "pending"]
            failed = [c for c in checks or [] if c.get("bucket") in ("fail", "cancel")]
            names = sorted(str(c.get("name")) for c in checks or [])
            if failed:
                self.failed_checks = failed
                failed_at = elapsed if failed_at is None else failed_at
            if failed_at is not None and (left <= 0 or elapsed - failed_at >= CHECKS_SETTLE_S
                                          or (failed and not pending)):
                return "failed"
            if checks == []:
                if elapsed >= grace:
                    return "none"
                pause = min(poll_s, grace - elapsed)
            passed = names if checks and not pending and not failed else None
            if passed and (passed == passed_before or left <= 0):
                return "passed"
            if left <= 0:
                return "timeout"
            passed_before = passed
            self._sleep(min(pause, left))

    def _checks(self, repo: Path, url: str) -> list[dict] | None:
        """The PR's checks now; None when gh gave no usable answer.

        With --json gh exits 0 whatever the results (older versions: 8 while pending), and 1 with only a
        message when there are no checks: the output decides, not the exit code.
        """
        try:
            proc = _run(["gh", "pr", "checks", url, "--json", "name,state,bucket,link"], Path(repo), GH_TIMEOUT)
            if (proc.stdout or "").strip():
                return json.loads(proc.stdout) or []
        except (GitError, ValueError):
            return None
        return [] if "no checks reported" in (proc.stderr or "") else None

    def failure_log(self, repo: Path) -> str:
        """The tail of the first failed GitHub Actions job's log, or "" (best effort)."""
        jobs = [re.search(r"/actions/runs/\d+/job/(\d+)", str(c.get("link"))) for c in self.failed_checks]
        job = next((m.group(1) for m in jobs if m), None)
        if job is None:
            return ""
        for attempt in range(2):
            try:
                log = self._gh(repo, ["run", "view", "--job", job, "--log-failed"])
                return re.sub(r"\x1b\[[0-9;]*m", "", log)[-FAILURE_LOG_CHARS:]
            except GitError:
                if attempt == 0:
                    self._sleep(5)  # the run can end a moment after its last job
        return ""

    def close_pr(self, repo: Path, url: str) -> None:
        self._gh(repo, ["pr", "close", url], with_repo=False)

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


def _reject(repo: Path, into: str, github: GitHub, pr_url: str) -> ChecksFailed:
    """CI failed: say so on the PR, close it, go back to `into`; returns the error to raise."""
    error = ChecksFailed([str(c.get("name")) for c in github.failed_checks], github.failure_log(repo), pr_url)
    log = error.log.replace("```", "'''")
    comment = f"Not merged: CI checks failed: {', '.join(error.checks)}."
    if log:
        comment += f"\n\n```text\n{log}\n```"
    for step in (lambda: github.comment(repo, pr_url, comment), lambda: github.close_pr(repo, pr_url)):
        try:
            step()
        except GitError:  # best effort: the failure itself is reported by the raised error
            pass
    git(["checkout", into], repo)
    return error


def integrate(repo: Path, branch: str, into: str, title: str, body: str, github: GitHub | None, *,
              squash: bool = True, wait_for_checks: bool = True, checks_timeout_s: int = 900) -> dict:
    """Bring `branch` into `into`: via a PR when GitHub is usable, else a local merge.

    With `squash` the branch becomes one commit titled `title`, else it is merged with a merge commit.
    Returns {mode, pr_url, merged, sha, pr_open[, error]}. Failed CI checks raise ChecksFailed and nothing
    is merged. If the PR cannot be merged for another reason it stays open and we merge locally
    (pr_open=True); if any gh/push step before that fails we merge locally with mode 'local-fallback' so
    the run continues.
    """
    if github is None or not github.available(repo):
        sha = _merge(repo, branch, into, title, squash)
        result = {"mode": "local", "pr_url": None, "merged": True, "sha": sha, "pr_open": False}
        if _origin_url(repo):  # publish right away: the last commit on the remote main is what counts
            error = _push_target(repo, into)
            result["sha"] = git(["rev-parse", "HEAD"], repo)  # a sync with origin moves it
            if error:
                result["error"] = error
        return result

    try:
        github.push(repo, into)  # the PR base must exist on origin
        github.push(repo, branch)
        pr_url = github.open_pr(repo, branch, into, title, body)
    except GitError as exc:
        sha = _merge(repo, branch, into, title, squash)
        return {"mode": "local-fallback", "pr_url": None, "merged": True, "sha": sha,
                "pr_open": False, "error": str(exc)[-300:]}

    note = ""
    if wait_for_checks:
        checks = github.wait_for_checks(repo, pr_url, checks_timeout_s, branch=branch)
        if checks == "failed":
            raise _reject(repo, into, github, pr_url)
        if checks == "timeout":  # the local gates passed: go on, but say so
            note = f"not verified by CI: checks unfinished or unreadable (limit {checks_timeout_s}s)"

    if github.merge_pr(repo, pr_url, squash=squash, subject=title):
        git(["checkout", into], repo)
        if _origin_url(repo):
            git(["pull", "--ff-only", "origin", into], repo)
        _delete_remote_branch(repo, branch, into)
        sha = git(["rev-parse", "HEAD"], repo)
        result = {"mode": "pr", "pr_url": pr_url, "merged": True, "sha": sha, "pr_open": False}
        return {**result, "error": note} if note else result

    blocked = getattr(github, "last_error", "")[-300:]
    if github.wait_for_checks(repo, pr_url, 0, branch=branch) == "failed":  # blocked by CI after all
        raise _reject(repo, into, github, pr_url)
    sha = _merge(repo, branch, into, title, squash)
    return {"mode": "pr", "pr_url": pr_url, "merged": False, "sha": sha, "pr_open": True,
            "error": "; ".join(part for part in (note, blocked) if part)}

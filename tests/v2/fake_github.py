"""A GitHub stand-in for tests: records calls, never touches the network."""
from __future__ import annotations

import tempfile
from pathlib import Path

from v2 import repo as repo_mod


class FakeGitHub:
    """Same methods as `v2.repo.GitHub`.

    With an `origin` remote, push really pushes and a successful merge_pr merges
    inside origin (via a temporary clone), like GitHub would. Without one, the
    merge happens in the local repo. A squash merge is authored by the GitHub account.
    """

    def __init__(self, merge_result: bool = True, is_available: bool = True, checks: str = "none"):
        self.checks = checks  # what wait_for_checks answers
        self.failed_checks: list[dict] = []
        self.merge_result = merge_result
        self.is_available = is_available
        self.last_error = "" if merge_result else "blocked by fake"
        self.calls: list[tuple] = []
        self._prs: dict[str, tuple[str, str]] = {}

    def available(self, repo: Path) -> bool:
        self.calls.append(("available",))
        return self.is_available

    def push(self, repo: Path, branch: str) -> None:
        self.calls.append(("push", branch))
        if repo_mod._origin_url(repo):
            repo_mod.git(["push", "-u", "origin", branch], repo)

    def open_pr(self, repo: Path, head: str, base: str, title: str, body: str) -> str:
        url = f"https://github.com/fake/repo/pull/{len(self._prs) + 1}"
        self._prs[url] = (head, base)
        self.calls.append(("open_pr", head, base, title, body))
        return url

    def wait_for_checks(self, repo: Path, url: str, timeout_s: float, poll_s: float = 10,
                        branch: str = "HEAD") -> str:
        self.calls.append(("wait_for_checks", url, timeout_s))
        if self.checks == "failed":
            self.failed_checks = [{"name": "build", "state": "FAILURE", "bucket": "fail", "link": ""}]
        return self.checks

    def failure_log(self, repo: Path) -> str:
        return "AssertionError: boom" if self.failed_checks else ""

    def close_pr(self, repo: Path, url: str) -> None:
        self.calls.append(("close_pr", url))

    def merge_pr(self, repo: Path, url: str, squash: bool = False, subject: str = "") -> bool:
        self.calls.append(("merge_pr", url))
        if not self.merge_result:
            return False
        head, base = self._prs[url]
        origin = repo_mod._origin_url(repo)
        if not origin:
            self._merge(repo, head, base, url, squash, subject)
            return True
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "remote"
            repo_mod.git(["clone", origin, str(clone)], Path(tmp))
            self._merge(clone, f"origin/{head}", base, url, squash, subject)
            repo_mod.git(["push", "origin", base], clone)
        return True

    def _merge(self, repo: Path, head: str, base: str, url: str, squash: bool, subject: str) -> None:
        if not squash:
            repo_mod.merge_local(repo, head, base, f"Merge {url}")
            return
        before = repo_mod.git(["rev-parse", base], repo)
        if repo_mod.squash_local(repo, head, base, subject) != before:
            repo_mod.git([*repo_mod.FACTORY_IDENTITY, "commit", "--amend", "--no-edit",
                          "--author", "octocat <octocat@users.noreply.github.com>"], repo)

    def comment(self, repo: Path, url: str, body: str) -> None:
        self.calls.append(("comment", url, body))

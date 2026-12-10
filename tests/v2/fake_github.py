"""A GitHub stand-in for tests: records calls, never touches the network."""
from __future__ import annotations

import tempfile
from pathlib import Path

from v2 import repo as repo_mod


class FakeGitHub:
    """Same methods as `v2.repo.GitHub`.

    With an `origin` remote, push really pushes and a successful merge_pr merges
    inside origin (via a temporary clone), like GitHub would. Without one, the
    merge happens in the local repo.
    """

    def __init__(self, merge_result: bool = True, is_available: bool = True):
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

    def merge_pr(self, repo: Path, url: str) -> bool:
        self.calls.append(("merge_pr", url))
        if not self.merge_result:
            return False
        head, base = self._prs[url]
        origin = repo_mod._origin_url(repo)
        if not origin:
            repo_mod.merge_local(repo, head, base, f"Merge {url}")
            return True
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "remote"
            repo_mod.git(["clone", origin, str(clone)], Path(tmp))
            repo_mod.merge_local(clone, f"origin/{head}", base, f"Merge {url}")
            repo_mod.git(["push", "origin", base], clone)
        return True

    def comment(self, repo: Path, url: str, body: str) -> None:
        self.calls.append(("comment", url, body))

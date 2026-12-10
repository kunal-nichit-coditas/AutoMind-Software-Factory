"""A GitHub stand-in for tests: records calls, never touches the network."""
from __future__ import annotations

from pathlib import Path

from v2 import repo as repo_mod


class FakeGitHub:
    """Same methods as `v2.repo.GitHub`. A successful merge_pr merges locally."""

    def __init__(self, merge_result: bool = True, is_available: bool = True):
        self.merge_result = merge_result
        self.is_available = is_available
        self.calls: list[tuple] = []
        self._prs: dict[str, tuple[str, str]] = {}

    def available(self, repo: Path) -> bool:
        self.calls.append(("available",))
        return self.is_available

    def push(self, repo: Path, branch: str) -> None:
        self.calls.append(("push", branch))

    def open_pr(self, repo: Path, head: str, base: str, title: str, body: str) -> str:
        url = f"https://github.com/fake/repo/pull/{len(self._prs) + 1}"
        self._prs[url] = (head, base)
        self.calls.append(("open_pr", head, base, title, body))
        return url

    def merge_pr(self, repo: Path, url: str) -> bool:
        self.calls.append(("merge_pr", url))
        if self.merge_result:
            head, base = self._prs[url]
            repo_mod.merge_local(repo, head, base, f"Merge {url}")
        return self.merge_result

    def comment(self, repo: Path, url: str, body: str) -> None:
        self.calls.append(("comment", url, body))

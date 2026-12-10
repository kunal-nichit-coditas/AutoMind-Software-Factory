"""Helpers that build tiny git repos for v2 tests."""
import subprocess
from pathlib import Path


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def _commit_repo(repo: Path, files: dict[str, str]) -> Path:
    """Write files, `git init -b main`, set a local identity and make one commit."""
    repo.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return repo


def make_python_repo(tmp: Path) -> Path:
    """A small module with two passing pytest tests (green baseline)."""
    return _commit_repo(Path(tmp) / "pyrepo", {
        "README.md": "# Calc\n\nA tiny calculator library.\n",
        "requirements.txt": "# no dependencies\n",
        "calc.py": "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n",
        "test_calc.py": ("from calc import add, sub\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
                         "def test_sub():\n    assert sub(3, 1) == 2\n"),
    })


def make_node_repo(tmp: Path) -> Path:
    """A package.json whose `test` script is `node --test`, plus one passing test."""
    return _commit_repo(Path(tmp) / "noderepo", {
        "README.md": "# Greeter\n",
        "package.json": '{\n  "name": "greeter",\n  "version": "1.0.0",\n  "scripts": {"test": "node --test"}\n}\n',
        "greet.js": "exports.greet = (name) => `hello ${name}`;\n",
        "greet.test.js": ("const test = require('node:test');\nconst assert = require('node:assert');\n"
                          "const { greet } = require('./greet');\n"
                          "test('greets', () => assert.strictEqual(greet('a'), 'hello a'));\n"),
    })


def make_no_tests_repo(tmp: Path) -> Path:
    """Source files and a README, but nothing that looks like a test setup."""
    return _commit_repo(Path(tmp) / "notests", {
        "README.md": "# Scripts\n",
        "tool.py": "print('hello')\n",
    })

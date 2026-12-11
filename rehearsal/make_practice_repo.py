"""Build the two practice repos used for rehearsals.

    python rehearsal/make_practice_repo.py [--out workspaces]

Creates `<out>/practice-py` (an expense tracker library + CLI, pytest) and `<out>/practice-js`
(a notes store, `node --test`). Each is a fresh git repo with one commit on `main` and passing tests.
An existing folder of the same name is deleted first.
"""
import argparse
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

PY_FILES = {
    "README.md": ("# Expenses\n\nA tiny expense tracker: a library (`expenses.py`) and a command line (`cli.py`).\n\n"
                  "```\npython cli.py add 12.5 food lunch\npython cli.py list\npython cli.py total\n```\n\n"
                  "Data is kept in `expenses.json` next to the script. Tests: `python -m pytest -q`.\n"),
    "requirements.txt": "pytest\n",
    ".gitignore": "__pycache__/\n.pytest_cache/\nexpenses.json\n",
    "expenses.py": '''"""Expense tracking: a list of dicts with amount, category and note."""
import json
from pathlib import Path


def add_expense(items: list[dict], amount: float, category: str, note: str = "") -> dict:
    """Append an expense and return it. The amount must be positive."""
    if amount <= 0:
        raise ValueError("amount must be positive")
    item = {"amount": round(float(amount), 2), "category": category.strip().lower(), "note": note}
    items.append(item)
    return item


def total(items: list[dict]) -> float:
    """The sum of all amounts."""
    return round(sum(item["amount"] for item in items), 2)


def by_category(items: list[dict]) -> dict[str, float]:
    """Total per category."""
    result: dict[str, float] = {}
    for item in items:
        result[item["category"]] = round(result.get(item["category"], 0) + item["amount"], 2)
    return result


def load(path: Path) -> list[dict]:
    """Read expenses from a JSON file (an empty list when it does not exist)."""
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def save(path: Path, items: list[dict]) -> None:
    Path(path).write_text(json.dumps(items, indent=2), encoding="utf-8")
''',
    "cli.py": '''"""Command line for the expense tracker: add, list, total."""
import argparse
from pathlib import Path

import expenses

DATA_FILE = Path(__file__).with_name("expenses.json")


def main(argv: list[str] | None = None, data_file: Path = DATA_FILE) -> int:
    parser = argparse.ArgumentParser(description="Expense tracker")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="add an expense")
    add.add_argument("amount", type=float)
    add.add_argument("category")
    add.add_argument("note", nargs="?", default="")
    sub.add_parser("list", help="list expenses")
    sub.add_parser("total", help="print the total")
    args = parser.parse_args(argv)

    items = expenses.load(data_file)
    if args.command == "add":
        try:
            expenses.add_expense(items, args.amount, args.category, args.note)
        except ValueError as error:
            print(f"error: {error}")
            return 1
        expenses.save(data_file, items)
        print("added")
    elif args.command == "list":
        for item in items:
            print(f"{item['amount']:.2f}  {item['category']}  {item['note']}")
    else:
        print(f"{expenses.total(items):.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
''',
    "test_expenses.py": '''import pytest

import expenses


def test_add_expense_normalises_category():
    items = []
    item = expenses.add_expense(items, 12.5, " Food ", "lunch")
    assert item == {"amount": 12.5, "category": "food", "note": "lunch"}
    assert items == [item]


def test_add_expense_rejects_non_positive_amount():
    with pytest.raises(ValueError):
        expenses.add_expense([], 0, "food")


def test_total_and_by_category():
    items = []
    expenses.add_expense(items, 10, "food")
    expenses.add_expense(items, 5.25, "travel")
    expenses.add_expense(items, 2.5, "food")
    assert expenses.total(items) == 17.75
    assert expenses.by_category(items) == {"food": 12.5, "travel": 5.25}


def test_save_and_load_round_trip(tmp_path):
    path = tmp_path / "data.json"
    assert expenses.load(path) == []
    items = []
    expenses.add_expense(items, 3, "misc")
    expenses.save(path, items)
    assert expenses.load(path) == items
''',
    "test_cli.py": '''import cli


def test_add_then_total(tmp_path, capsys):
    data = tmp_path / "e.json"
    assert cli.main(["add", "4.5", "food", "tea"], data_file=data) == 0
    assert cli.main(["total"], data_file=data) == 0
    assert capsys.readouterr().out.strip().endswith("4.50")


def test_add_rejects_negative_amount(tmp_path, capsys):
    assert cli.main(["add", "-1", "food"], data_file=tmp_path / "e.json") == 1
    assert "error" in capsys.readouterr().out
''',
}

JS_FILES = {
    "README.md": ("# Notes\n\nA tiny in-memory notes store (`src/notes.js`).\n\n"
                  "```js\nconst { createStore } = require('./src/notes');\nconst store = createStore();\n"
                  "store.add('buy milk');\n```\n\nTests: `npm test` (uses `node --test`, no dependencies).\n"),
    ".gitignore": "node_modules/\n",
    "package.json": ('{\n  "name": "practice-notes",\n  "version": "1.0.0",\n  "description": "A tiny notes store",\n'
                     '  "main": "src/notes.js",\n  "scripts": {"test": "node --test"}\n}\n'),
    "src/notes.js": '''// An in-memory notes store.
function createStore() {
  const notes = [];
  let nextId = 1;

  return {
    add(text) {
      if (typeof text !== 'string' || text.trim() === '') throw new Error('text is required');
      const note = { id: nextId++, text: text.trim() };
      notes.push(note);
      return note;
    },
    list() {
      return notes.map((note) => ({ ...note }));
    },
    remove(id) {
      const index = notes.findIndex((note) => note.id === id);
      if (index === -1) return false;
      notes.splice(index, 1);
      return true;
    },
    search(term) {
      const needle = String(term).toLowerCase();
      return notes.filter((note) => note.text.toLowerCase().includes(needle)).map((note) => ({ ...note }));
    },
  };
}

module.exports = { createStore };
''',
    "test/notes.test.js": '''const test = require('node:test');
const assert = require('node:assert');
const { createStore } = require('../src/notes');

test('add trims the text and assigns increasing ids', () => {
  const store = createStore();
  assert.deepStrictEqual(store.add('  buy milk '), { id: 1, text: 'buy milk' });
  assert.strictEqual(store.add('call mum').id, 2);
});

test('add rejects blank text', () => {
  assert.throws(() => createStore().add('   '), /text is required/);
});

test('remove deletes by id', () => {
  const store = createStore();
  const { id } = store.add('one');
  assert.strictEqual(store.remove(id), true);
  assert.strictEqual(store.remove(id), false);
  assert.deepStrictEqual(store.list(), []);
});

test('search is case-insensitive', () => {
  const store = createStore();
  store.add('Buy MILK');
  store.add('walk the dog');
  assert.deepStrictEqual(store.search('milk').map((n) => n.id), [1]);
});
''',
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _make_writable_and_retry(function, path, _error) -> None:
    os.chmod(path, stat.S_IWRITE)  # git marks object files read-only
    function(path)


def build_repo(folder: Path, files: dict[str, str]) -> Path:
    """Write `files` into a fresh git repo at `folder` and commit them on `main`."""
    if folder.exists():
        if sys.version_info >= (3, 12):
            shutil.rmtree(folder, onexc=_make_writable_and_retry)
        else:
            shutil.rmtree(folder, onerror=_make_writable_and_retry)
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "init", "-b", "main", str(folder)], check=True, capture_output=True, text=True)
    _git(folder, "config", "user.name", "Practice Author")
    _git(folder, "config", "user.email", "practice@example.com")
    _git(folder, "config", "core.autocrlf", "false")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-m", "Initial commit")
    return folder


def make_practice_repos(out: Path) -> tuple[Path, Path]:
    """Create practice-py and practice-js under `out`; returns both paths."""
    out = Path(out)
    return build_repo(out / "practice-py", PY_FILES), build_repo(out / "practice-js", JS_FILES)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the rehearsal practice repos.")
    parser.add_argument("--out", default="workspaces", help="parent folder (default: workspaces)")
    args = parser.parse_args()
    for repo in make_practice_repos(Path(args.out)):
        print(f"created {repo}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

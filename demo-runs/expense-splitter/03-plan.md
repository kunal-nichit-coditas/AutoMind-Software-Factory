# File List

* `main.py`
* `test_settlements.py`

# Functions per File

## `main.py`

* `load_expenses(file_path: str) -> list[dict]`: Reads and parses expense data from a JSON file path.
* `calculate_net_balances(expenses: list[dict]) -> dict[str, float]`: Calculates net financial balance per person from valid expense records.
* `simplify_debts(balances: dict[str, float]) -> list[tuple[str, str, float]]`: Minimizes transactions required to settle all debts using a greedy algorithm.
* `format_settlements(settlements: list[tuple[str, str, float]]) -> str`: Converts calculated settlements into a sorted human-readable output string.
* `main() -> None`: Processes command-line arguments, executes debt settlement pipeline, and manages standard output and exit codes.

## `test_settlements.py`

* `test_ac1_single_equal_split()`: Verifies equal split of a single expense between participants (AC1).
* `test_ac2_balanced_expenses()`: Verifies output when expenses naturally cancel out leaving zero net debt (AC2).
* `test_ac3_multi_person_multi_expense()`: Verifies greedy debt simplification across multiple expenses and people (AC3).
* `test_ac4_missing_file_error(capsys, monkeypatch)`: Verifies error handling, stderr message, and exit code for missing input file (AC4).

# Test Table

| Acceptance Criterion | Test Function |
| --- | --- |
| AC1: Single equal split expense | `test_ac1_single_equal_split` |
| AC2: Balanced expenses resulting in no debt | `test_ac2_balanced_expenses` |
| AC3: Multi-person, multi-expense simplification | `test_ac3_multi_person_multi_expense` |
| AC4: Non-existent input file error handling | `test_ac4_missing_file_error` |
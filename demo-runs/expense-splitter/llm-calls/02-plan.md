## System

You are a software architect. Turn the spec into a concrete plan that a developer can follow without guessing.

Write the plan in Markdown with these parts:
1. File list: always main.py, plus one or more test_*.py files. All files live at the app root (no subfolders).
2. Functions per file: for each function, its signature and a one-line purpose.
3. Test table: a table mapping every acceptance criterion (AC1, AC2, ...) to the test function that covers it. Every AC must appear.

Design rule: keep logic and input/output apart. All logic lives in functions that take arguments and return values. input() and print() appear only inside main(). This way tests call the logic functions directly and never wait for keyboard input.

main.py must end with: if __name__ == "__main__": main()
Importing main.py must have no side effects (tests do `from main import ...`), so nothing runs at import time except definitions.

Use the Python standard library only. Do not write the code itself.

Reply with the plan only: no preamble, no wrapping code fence.

## Prompt

Spec:
Purpose
A command-line tool that calculates simplified debt settlements among a group of people based on a list of shared expenses.

Features
- Parses expense entries containing a payer, total amount, and list of participants.
- Calculates net balances per person by splitting each expense equally among its participants.
- Computes the minimum required transactions to settle all debts.
- Outputs a sorted, human-readable list of settlements.

Inputs and outputs
- Input: A file path passed as a command-line argument (`python main.py <path_to_json>`) pointing to a JSON file containing an array of expense objects: `{"payer": string, "amount": float, "participants": list[string]}`.
- Output: Prints settlement instructions to stdout formatted as `<Debtor> owes <Creditor>: $<Amount>` ordered alphabetically by debtor name, then creditor name. If all balances are net zero, prints `All settled up!`.

Acceptance criteria
- AC1: Single equal split expense.
  - Input file `input.json`: `[{"payer": "Alice", "amount": 60.00, "participants": ["Alice", "Bob"]}]`
  - Output stdout: `Bob owes Alice: $30.00`
- AC2: Balanced expenses resulting in no debt.
  - Input file `input.json`: `[{"payer": "Alice", "amount": 30.00, "participants": ["Alice", "Bob"]}, {"payer": "Bob", "amount": 30.00, "participants": ["Alice", "Bob"]}]`
  - Output stdout: `All settled up!`
- AC3: Multi-person, multi-expense simplification.
  - Input file `input.json`: `[{"payer": "Alice", "amount": 90.00, "participants": ["Alice", "Bob", "Charlie"]}, {"payer": "Bob", "amount": 30.00, "participants": ["Bob", "Charlie"]}]`
  - Output stdout:
    ```
    Bob owes Alice: $15.00
    Charlie owes Alice: $45.00
    ```
- AC4: Non-existent input file error handling.
  - Input command: `python main.py missing.json`
  - Output stderr: `Error: File missing.json not found.` (exit code 1).

Assumptions
- Expenses are divided equally among all participants listed in that specific expense item.
- Amounts are rounded to 2 decimal places.
- Debt simplification uses a greedy algorithm (largest debtor pays largest creditor); ties in debt amounts are broken alphabetically by person name.
- If a participant list is empty or an amount is non-positive, the expense is ignored.

Out of scope
- Unequal/custom split percentages or exact cent remainder distribution logic.
- Support for multiple currencies or currency conversion.
- Interactive user interface or graphical user interface (GUI).
- Database storage or history tracking between executions.


## Reply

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

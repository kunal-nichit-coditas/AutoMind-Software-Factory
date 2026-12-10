## System

You are a Python developer. Write the program and its tests from the spec and plan.

Reply with files only, in exactly this format, every file complete (never a diff or a fragment):
=== FILE: relative/path.py ===
<full file content>

Rules:
- Standard library only. No third-party packages.
- main.py is the entry point. It must import with no side effects and end with:
  if __name__ == "__main__":
      main()
- Put the logic in functions that take arguments and return values. Use input() and print() only inside main().
- Write tests in test_*.py files at the app root. They import from the app's modules (for example: from main import add).
- Tests never call input(), never wait on the user, and are deterministic (no real clock, no unseeded randomness).
- Cover every acceptance criterion in the spec with at least one test.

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

Plan:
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


## Reply

=== FILE: main.py ===
import json
import os
import sys


def load_expenses(file_path: str) -> list[dict]:
    """Reads and parses expense data from a JSON file path."""
    if not os.path.exists(file_path):
        raise FileNotFoundError(f"File {file_path} not found.")
    with open(file_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        return []
    return data


def calculate_net_balances(expenses: list[dict]) -> dict[str, float]:
    """Calculates net financial balance per person from valid expense records."""
    balances: dict[str, float] = {}
    for item in expenses:
        if not isinstance(item, dict):
            continue
        payer = item.get("payer")
        amount = item.get("amount", 0)
        participants = item.get("participants", [])

        if not payer or not isinstance(participants, list) or len(participants) == 0:
            continue
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            continue

        if amount <= 0:
            continue

        if payer not in balances:
            balances[payer] = 0.0
        balances[payer] += amount

        share = amount / len(participants)
        for p in participants:
            if p not in balances:
                balances[p] = 0.0
            balances[p] -= share

    cleaned: dict[str, float] = {}
    for person, bal in balances.items():
        r_bal = round(bal, 2)
        if abs(r_bal) > 0.001:
            cleaned[person] = r_bal
        else:
            cleaned[person] = 0.0
    return cleaned


def simplify_debts(balances: dict[str, float]) -> list[tuple[str, str, float]]:
    """Minimizes transactions required to settle all debts using a greedy algorithm."""
    debtors = []
    creditors = []
    for person, bal in balances.items():
        r_bal = round(bal, 2)
        if r_bal < -0.001:
            debtors.append({"name": person, "amount": round(-r_bal, 2)})
        elif r_bal > 0.001:
            creditors.append({"name": person, "amount": round(r_bal, 2)})

    settlements = []
    while debtors and creditors:
        debtors.sort(key=lambda d: (-d["amount"], d["name"]))
        creditors.sort(key=lambda c: (-c["amount"], c["name"]))

        d = debtors[0]
        c = creditors[0]

        settle_amount = round(min(d["amount"], c["amount"]), 2)
        if settle_amount > 0:
            settlements.append((d["name"], c["name"], settle_amount))
            d["amount"] = round(d["amount"] - settle_amount, 2)
            c["amount"] = round(c["amount"] - settle_amount, 2)

        if d["amount"] <= 0.001:
            debtors.pop(0)
        if c["amount"] <= 0.001:
            creditors.pop(0)

    return settlements


def format_settlements(settlements: list[tuple[str, str, float]]) -> str:
    """Converts calculated settlements into a sorted human-readable output string."""
    if not settlements:
        return "All settled up!"
    sorted_settlements = sorted(settlements, key=lambda x: (x[0], x[1]))
    lines = [
        f"{debtor} owes {creditor}: ${amount:.2f}"
        for debtor, creditor, amount in sorted_settlements
    ]
    return "\n".join(lines)


def main() -> None:
    """Processes command-line arguments, executes debt settlement pipeline, and manages standard output and exit codes."""
    if len(sys.argv) < 2:
        sys.stderr.write("Error: Missing input file path.\n")
        sys.exit(1)

    file_path = sys.argv[1]
    try:
        expenses = load_expenses(file_path)
    except FileNotFoundError:
        sys.stderr.write(f"Error: File {file_path} not found.\n")
        sys.exit(1)
    except Exception as e:
        sys.stderr.write(f"Error: {e}\n")
        sys.exit(1)

    balances = calculate_net_balances(expenses)
    settlements = simplify_debts(balances)
    output = format_settlements(settlements)
    print(output)


if __name__ == "__main__":
    main()


=== FILE: test_settlements.py ===
import json
import os
import sys
import tempfile
from main import (
    calculate_net_balances,
    format_settlements,
    load_expenses,
    main,
    simplify_debts,
)


def test_ac1_single_equal_split():
    expenses = [{"payer": "Alice", "amount": 60.00, "participants": ["Alice", "Bob"]}]
    balances = calculate_net_balances(expenses)
    settlements = simplify_debts(balances)
    output = format_settlements(settlements)
    assert output == "Bob owes Alice: $30.00"


def test_ac2_balanced_expenses():
    expenses = [
        {"payer": "Alice", "amount": 30.00, "participants": ["Alice", "Bob"]},
        {"payer": "Bob", "amount": 30.00, "participants": ["Alice", "Bob"]},
    ]
    balances = calculate_net_balances(expenses)
    settlements = simplify_debts(balances)
    output = format_settlements(settlements)
    assert output == "All settled up!"


def test_ac3_multi_person_multi_expense():
    expenses = [
        {"payer": "Alice", "amount": 90.00, "participants": ["Alice", "Bob", "Charlie"]},
        {"payer": "Bob", "amount": 30.00, "participants": ["Bob", "Charlie"]},
    ]
    balances = calculate_net_balances(expenses)
    settlements = simplify_debts(balances)
    output = format_settlements(settlements)
    expected = "Bob owes Alice: $15.00\nCharlie owes Alice: $45.00"
    assert output == expected


def test_ac4_missing_file_error(capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["main.py", "missing.json"])
    try:
        main()
    except SystemExit as e:
        assert e.code == 1
    else:
        assert False, "Expected SystemExit"
    captured = capsys.readouterr()
    assert captured.err == "Error: File missing.json not found.\n"


def test_ignored_expenses():
    expenses = [
        {"payer": "Alice", "amount": -10.00, "participants": ["Alice", "Bob"]},
        {"payer": "Bob", "amount": 50.00, "participants": []},
        {"payer": "Charlie", "amount": 0.00, "participants": ["Charlie"]},
    ]
    balances = calculate_net_balances(expenses)
    settlements = simplify_debts(balances)
    output = format_settlements(settlements)
    assert output == "All settled up!"


def test_tie_breaking_debtors_and_creditors():
    # Alice and Bob both owe 20 to Charlie
    # Charlie paid 40 for Alice, Bob
    expenses_1 = [{"payer": "Charlie", "amount": 40.00, "participants": ["Alice", "Bob"]}]
    balances_1 = calculate_net_balances(expenses_1)
    settlements_1 = simplify_debts(balances_1)
    output_1 = format_settlements(settlements_1)
    assert output_1 == "Alice owes Charlie: $20.00\nBob owes Charlie: $20.00"

    # Charlie owes 40 to Alice and Bob (20 each)
    expenses_2 = [
        {"payer": "Alice", "amount": 20.00, "participants": ["Charlie"]},
        {"payer": "Bob", "amount": 20.00, "participants": ["Charlie"]},
    ]
    balances_2 = calculate_net_balances(expenses_2)
    settlements_2 = simplify_debts(balances_2)
    output_2 = format_settlements(settlements_2)
    assert output_2 == "Charlie owes Alice: $20.00\nCharlie owes Bob: $20.00"


def test_main_integration(capsys, monkeypatch):
    data = [{"payer": "Alice", "amount": 60.00, "participants": ["Alice", "Bob"]}]
    with tempfile.NamedTemporaryFile("w", delete=False, suffix=".json") as f:
        json.dump(data, f)
        temp_path = f.name

    try:
        monkeypatch.setattr(sys, "argv", ["main.py", temp_path])
        main()
        captured = capsys.readouterr()
        assert captured.out.strip() == "Bob owes Alice: $30.00"
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


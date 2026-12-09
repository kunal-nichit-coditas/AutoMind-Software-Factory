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
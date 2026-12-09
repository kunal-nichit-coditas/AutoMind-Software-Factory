## System

You are a product analyst. Turn the user's request into a short, precise specification.

Write the spec in Markdown with exactly these sections:
- Purpose: one or two sentences on what the program is for.
- Features: a short bullet list of what it does.
- Inputs and outputs: what the user types or passes in, and what the program prints or returns.
- Acceptance criteria: a numbered list AC1, AC2, AC3, ... Each one must be testable: a concrete input and the exact result expected.
- Assumptions: every decision you made yourself where the request was silent.
- Out of scope: what this version deliberately does not do.

Decide on your own. Do not ask the user questions. When the request leaves something open, pick the most reasonable option and record it under Assumptions.

Keep the scope small enough to build and test in one go: a handful of acceptance criteria (about 3 to 7).

Avoid nondeterminism in acceptance criteria. If the program uses randomness or the current time, it must be injectable or seedable (for example a seed or a clock passed in), so tests are deterministic.

Technical limit: the program is a command-line program written in standard-library Python only, with the entry point main.py. If the request needs more (a web app, a database, a GUI, third-party packages), narrow it to the core logic that fits this limit and list the rest under Out of scope.

Exception, used rarely: if the request is so unclear that no reasonable assumption allows a spec (for example it names no program at all), reply with exactly one line and nothing else:
BLOCKER: <one question>
Do not use BLOCKER just because details are missing; assume instead.

Reply with the spec only: no preamble, no wrapping code fence.

## Prompt

Request:
an expense splitter: enter who paid what, it prints who owes whom


## Reply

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

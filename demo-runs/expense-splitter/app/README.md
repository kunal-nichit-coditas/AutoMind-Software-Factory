# Debt Settlement Calculator

A command-line tool that calculates simplified debt settlements among a group of people based on a JSON list of shared expenses.

## Overview

The application parses expense records, calculates net balances by splitting each valid expense equally among its participants, and uses a greedy algorithm to determine the minimum number of transactions required to settle all debts.

## Input Format

The input must be a JSON file containing an array of expense objects structured as follows:

```json
[
  {
    "payer": "Alice",
    "amount": 90.00,
    "participants": ["Alice", "Bob", "Charlie"]
  },
  {
    "payer": "Bob",
    "amount": 30.00,
    "participants": ["Bob", "Charlie"]
  }
]
```

*Note: Expenses with non-positive amounts, missing payers, or empty participant lists are ignored.*

## Usage

Run the program by passing the path to the JSON file as a command-line argument:

```bash
python main.py <path_to_json>
```

### Example

```bash
python main.py input.json
```

**Output:**
```
Bob owes Alice: $15.00
Charlie owes Alice: $45.00
```

If all net balances are zero, the program outputs:
```
All settled up!
```

## Running Tests

Execute the test suite with `pytest`:

```bash
python -m pytest
```

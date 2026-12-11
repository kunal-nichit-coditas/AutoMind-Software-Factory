# Problem: monthly budgets for the expense tracker

The expense tracker (`expenses.py`, `cli.py`) records spending but cannot warn about overspending.

Add budgets:

1. A budget is a spending limit per category (for example food: 100).
2. `expenses.py` gets `set_budget(budgets, category, limit)` (limit must be positive) and
   `over_budget(items, budgets)` returning the categories whose total exceeds their limit, with the overspend
   amount, for example `{"food": 12.5}`.
3. The CLI gets `budget <category> <limit>` (saves it in `budgets.json` next to the script) and `check`, which
   prints one line per overspent category (`food: over by 12.50`) or `within budget`.
4. Existing commands and tests keep working. New behaviour needs tests.

Acceptance hints:
- `over_budget` with food spend 112.5 and a food limit of 100 returns `{"food": 12.5}`.
- A category with no budget is never reported.
- `set_budget(budgets, "food", 0)` raises `ValueError`.

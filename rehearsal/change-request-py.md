Also add a CSV export: `expenses.to_csv(items)` returns CSV text with the header `amount,category,note`, and the
CLI gets an `export` command that prints it. Notes containing commas must be quoted correctly. Add tests.

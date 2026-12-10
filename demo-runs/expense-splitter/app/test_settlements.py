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

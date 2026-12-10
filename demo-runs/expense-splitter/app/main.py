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

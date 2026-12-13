"""Budget spending follows the dashboard: ignored transactions do not count."""
from datetime import date
from decimal import Decimal

from helpers import API, auth, create_category, list_transactions, upload_csv


def test_budget_spending_excludes_ignored(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    r = client.post(f"{API}/budgets/", headers=auth(token), json={"category_id": category_id, "amount": "100.00"})
    assert r.status_code == 201, r.text
    budget_id = r.json()["id"]
    upload_csv(client, token, [[date.today().replace(day=1).isoformat(), "-42.50", "NETFLIX monthly"]])
    txn_id = list_transactions(client, token)[0]["id"]
    r = client.post(f"{API}/transactions/{txn_id}/categorize", headers=auth(token), json={"category_id": category_id})
    assert r.status_code == 200, r.text

    def spent() -> Decimal:
        budgets = client.get(f"{API}/budgets/", headers=auth(token)).json()
        return Decimal(next(b for b in budgets if b["id"] == budget_id)["spent"])

    def expense_totals() -> list[Decimal]:
        breakdown = client.get(f"{API}/dashboard/", headers=auth(token)).json()["expense_breakdown"]
        return [Decimal(entry["total"]) for entry in breakdown]

    assert spent() == Decimal("42.50")
    assert expense_totals() == [Decimal("42.50")]

    r = client.patch(f"{API}/transactions/{txn_id}", headers=auth(token), json={"status": "ignored"})
    assert r.status_code == 200, r.text

    assert spent() == Decimal("0.00")
    assert Decimal("42.50") not in expense_totals()

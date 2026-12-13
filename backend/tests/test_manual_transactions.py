"""Manual transaction creation (Task 1.7)."""
from helpers import auth, create_category, list_transactions, upload_csv

API = "/api/v1"
URL = f"{API}/transactions/"


def _payload(**overrides) -> dict:
    """The manual transaction dialog's payload (frontend/src/api/transactions.ts)."""
    payload = {"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": None}
    payload.update(overrides)
    return payload


def test_manual_transaction_is_created_uncategorized(client, make_user):
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload())

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "uncategorized"
    assert body["category_id"] is None
    assert body["import_job_id"] is None
    assert body["date"] == "2026-01-05"
    assert body["amount"] == "-12.50"
    assert body["description"] == "Coffee"


def test_manual_transaction_with_category_is_categorized(client, make_user):
    _, token = make_user()
    category = create_category(client, token, "Food")

    r = client.post(URL, headers=auth(token), json=_payload(category_id=category["id"]))

    assert r.status_code == 201, r.text
    assert r.json()["status"] == "categorized"
    assert r.json()["category_id"] == category["id"]


def test_manual_transaction_rejects_foreign_category(client, make_user):
    _, token = make_user()
    _, other_token = make_user()
    foreign = create_category(client, other_token, "Foreign")

    r = client.post(URL, headers=auth(token), json=_payload(category_id=foreign["id"]))

    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "Category not found."
    assert list_transactions(client, token) == []


def test_manual_transaction_rejects_zero_amount(client, make_user):
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload(amount="0.00"))

    assert r.status_code == 422, r.text
    assert "Amount must not be zero." in r.text


def test_manual_transaction_strips_description(client, make_user):
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload(description="  Coffee  "))

    assert r.status_code == 201, r.text
    assert r.json()["description"] == "Coffee"

    blank = client.post(URL, headers=auth(token), json=_payload(description="   "))
    assert blank.status_code == 422, blank.text


def test_import_skips_manually_entered_duplicate(client, make_user):
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload())
    assert created.status_code == 201, created.text

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])

    assert job["status"] == "completed"
    assert job["duplicate_rows"] == 1
    assert job["processed_rows"] == 0
    matching = [t for t in list_transactions(client, token) if t["description"] == "Coffee"]
    assert len(matching) == 1
    assert matching[0]["id"] == created.json()["id"]

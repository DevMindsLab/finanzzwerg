"""category_id references must stay inside the owning user's account.

Reads were already user-scoped (a direct GET of a foreign category is 404);
these tests cover the write paths that embed a category_id.
"""
from helpers import auth, create_category, list_transactions, upload_csv

API = "/api/v1"


def test_rule_cannot_be_created_for_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]

    response = client.post(
        f"{API}/rules/", headers=auth(bob), json={"name": "r", "pattern": "x", "category_id": foreign}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Category not found."
    assert client.get(f"{API}/rules/", headers=auth(bob)).json() == []


def test_rule_can_be_created_for_own_category(client, make_user):
    _, bob = make_user()
    own = create_category(client, bob, "Bob own")["id"]

    response = client.post(
        f"{API}/rules/", headers=auth(bob), json={"name": "r", "pattern": "x", "category_id": own}
    )

    assert response.status_code == 201
    assert response.json()["category"]["id"] == own


def test_rule_can_be_moved_to_own_category(client, make_user):
    _, bob = make_user()
    first = create_category(client, bob, "Bob first")["id"]
    second = create_category(client, bob, "Bob second")["id"]
    rule_id = client.post(
        f"{API}/rules/", headers=auth(bob), json={"name": "r", "pattern": "x", "category_id": first}
    ).json()["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(bob), json={"category_id": second})

    assert response.status_code == 200
    assert response.json()["category"]["id"] == second


def test_rule_cannot_be_moved_to_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]
    own = create_category(client, bob, "Bob own")["id"]
    rule_id = client.post(
        f"{API}/rules/", headers=auth(bob), json={"name": "r", "pattern": "x", "category_id": own}
    ).json()["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(bob), json={"category_id": foreign})

    assert response.status_code == 404
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(bob)).json()["category_id"] == own


def test_budget_cannot_be_created_for_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]

    response = client.post(f"{API}/budgets/", headers=auth(bob), json={"category_id": foreign, "amount": "100.00"})

    assert response.status_code == 404
    assert client.get(f"{API}/budgets/", headers=auth(bob)).json() == []


def test_budget_can_be_created_for_own_category(client, make_user):
    _, bob = make_user()
    own = create_category(client, bob, "Bob own")["id"]

    response = client.post(f"{API}/budgets/", headers=auth(bob), json={"category_id": own, "amount": "100.00"})

    assert response.status_code == 201
    assert response.json()["category"]["id"] == own


def test_categorize_rejects_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]
    upload_csv(client, bob, [["2026-11-03", "-10.00", "coffee"]])
    txn_id = list_transactions(client, bob)[0]["id"]

    response = client.post(f"{API}/transactions/{txn_id}/categorize", headers=auth(bob), json={"category_id": foreign})

    assert response.status_code == 404
    txn = client.get(f"{API}/transactions/{txn_id}", headers=auth(bob)).json()
    assert txn["category_id"] is None
    assert txn["status"] == "uncategorized"


def test_bulk_categorize_rejects_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]
    upload_csv(client, bob, [["2026-11-03", "-10.00", "coffee"]])
    txn_id = list_transactions(client, bob)[0]["id"]

    response = client.post(
        f"{API}/transactions/bulk-categorize", headers=auth(bob), json={"transaction_ids": [txn_id], "category_id": foreign}
    )

    assert response.status_code == 404
    assert client.get(f"{API}/transactions/{txn_id}", headers=auth(bob)).json()["category_id"] is None


def test_bulk_categorize_works_with_own_category(client, make_user):
    _, bob = make_user()
    own = create_category(client, bob, "Bob own")["id"]
    upload_csv(client, bob, [["2026-11-03", "-10.00", "coffee"]])
    txn_id = list_transactions(client, bob)[0]["id"]

    response = client.post(
        f"{API}/transactions/bulk-categorize", headers=auth(bob), json={"transaction_ids": [txn_id], "category_id": own}
    )

    assert response.status_code == 200
    assert response.json() == {"updated": 1}
    assert client.get(f"{API}/transactions/{txn_id}", headers=auth(bob)).json()["category_id"] == own


def test_transaction_update_allows_clearing_the_category(client, make_user):
    _, bob = make_user()
    own = create_category(client, bob, "Bob own")["id"]
    upload_csv(client, bob, [["2026-11-03", "-10.00", "coffee"]])
    txn_id = list_transactions(client, bob)[0]["id"]
    assert client.post(f"{API}/transactions/{txn_id}/categorize", headers=auth(bob), json={"category_id": own}).status_code == 200

    response = client.patch(f"{API}/transactions/{txn_id}", headers=auth(bob), json={"category_id": None})

    assert response.status_code == 200
    assert response.json()["category_id"] is None


def test_transaction_update_rejects_another_users_category(client, make_user):
    _, alice = make_user()
    _, bob = make_user()
    foreign = create_category(client, alice, "Alice private")["id"]
    upload_csv(client, bob, [["2026-11-03", "-10.00", "coffee"]])
    txn_id = list_transactions(client, bob)[0]["id"]

    response = client.patch(f"{API}/transactions/{txn_id}", headers=auth(bob), json={"category_id": foreign})

    assert response.status_code == 404
    assert client.get(f"{API}/transactions/{txn_id}", headers=auth(bob)).json()["category_id"] is None

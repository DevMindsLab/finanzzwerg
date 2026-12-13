"""Explicit null on a field that maps to a NOT NULL column: 422 instead of a database error."""
import pytest

from helpers import API, auth, create_category, list_transactions, upload_csv


def _assert_rejected(response, field: str) -> None:
    assert response.status_code == 422, response.text
    assert f"{field} cannot be null." in response.text


@pytest.mark.parametrize("field", ["name", "pattern", "match_type", "category_id", "is_active", "priority"])
def test_rule_update_rejects_null_on_required_fields(client, make_user, field):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule = client.post(
        f"{API}/rules/", headers=auth(token), json={"name": "r", "pattern": "coffee", "category_id": category_id}
    ).json()
    path = f"{API}/rules/{rule['id']}"

    response = client.patch(path, headers=auth(token), json={field: None})

    _assert_rejected(response, field)
    assert client.get(path, headers=auth(token)).json() == rule


@pytest.mark.parametrize("field", ["name", "color", "is_income"])
def test_category_update_rejects_null_on_required_fields(client, make_user, field):
    _, token = make_user()
    category = create_category(client, token, "Pets")
    path = f"{API}/categories/{category['id']}"

    response = client.patch(path, headers=auth(token), json={field: None})

    _assert_rejected(response, field)
    assert client.get(path, headers=auth(token)).json() == category


@pytest.mark.parametrize("field", ["date", "amount", "description", "status"])
def test_transaction_update_rejects_null_on_required_fields(client, make_user, field):
    _, token = make_user()
    upload_csv(client, token, [["2026-11-03", "-9.99", "Bakery"]])
    txn = list_transactions(client, token)[0]
    path = f"{API}/transactions/{txn['id']}"

    response = client.patch(path, headers=auth(token), json={field: None})

    _assert_rejected(response, field)
    assert client.get(path, headers=auth(token)).json() == txn


def test_transaction_update_still_allows_null_category(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Pets")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "Bakery"]])
    txn_id = list_transactions(client, token)[0]["id"]
    linked = client.patch(f"{API}/transactions/{txn_id}", headers=auth(token), json={"category_id": category_id})
    assert (linked.status_code, linked.json()["category_id"]) == (200, category_id)

    unlinked = client.patch(f"{API}/transactions/{txn_id}", headers=auth(token), json={"category_id": None})

    assert unlinked.status_code == 200, unlinked.text
    assert unlinked.json()["category_id"] is None


def test_budget_update_rejects_null_amount(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Pets")["id"]
    budget = client.post(f"{API}/budgets/", headers=auth(token), json={"category_id": category_id, "amount": "100.00"}).json()
    path = f"{API}/budgets/{budget['id']}"

    response = client.put(path, headers=auth(token), json={"amount": None})

    _assert_rejected(response, "amount")
    after = client.get(f"{API}/budgets/", headers=auth(token)).json()[0]
    assert (after["id"], after["amount"]) == (budget["id"], "100.00")


def test_budget_update_still_requires_amount(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Pets")["id"]
    budget = client.post(f"{API}/budgets/", headers=auth(token), json={"category_id": category_id, "amount": "100.00"}).json()

    response = client.put(f"{API}/budgets/{budget['id']}", headers=auth(token), json={})

    assert response.status_code == 422, response.text
    assert client.get(f"{API}/budgets/", headers=auth(token)).json()[0]["amount"] == "100.00"


@pytest.mark.parametrize("field", ["name", "profile"])
def test_csv_preset_update_rejects_null_on_required_fields(client, make_user, field):
    _, token = make_user()
    preset = client.post(f"{API}/presets/", headers=auth(token), json={"name": "Bank", "profile": {"delimiter": ";"}}).json()
    path = f"{API}/presets/{preset['id']}"

    response = client.put(path, headers=auth(token), json={field: None})

    _assert_rejected(response, field)
    assert client.get(f"{API}/presets/", headers=auth(token)).json() == [preset]


def test_user_profile_null_email_is_ignored_not_an_error(client, make_user):
    # users.email is NOT NULL, but a null in the profile update means "leave the
    # email as it is"; there is no name field to guard.
    email, token = make_user()

    response = client.patch(f"{API}/auth/me", headers=auth(token), json={"email": None})

    assert response.status_code == 200, response.text
    assert response.json()["email"] == email

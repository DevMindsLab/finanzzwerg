"""Auto rules created while categorizing are validated before anything is written."""
from helpers import API, auth, create_category, list_transactions, upload_csv

# Nested bounded repeats whose compilation runs for minutes.
PATHOLOGICAL_COMPILE_PATTERN = r"(?:(?:(?:a{1000}){1000}){1000})"


def _categorize(client, token: str, txn_id: int, category_id: int, **fields):
    payload = {"category_id": category_id, **fields}
    return client.post(f"{API}/transactions/{txn_id}/categorize", headers=auth(token), json=payload)


def _one_transaction(client, token: str) -> dict:
    upload_csv(client, token, [["2026-11-03", "-9.99", "Bakery"]])
    return list_transactions(client, token)[0]


def test_categorize_with_invalid_auto_rule_is_422_and_leaves_transaction_unchanged(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    txn = _one_transaction(client, token)

    response = _categorize(client, token, txn["id"], category_id, create_rule=True, rule_pattern="(")

    assert response.status_code == 422, response.text
    assert "regular expression" in str(response.json()["detail"])
    after = client.get(f"{API}/transactions/{txn['id']}", headers=auth(token)).json()
    assert (after["category_id"], after["status"]) == (None, "uncategorized")
    assert client.get(f"{API}/rules/", headers=auth(token)).json() == []


def test_categorize_with_too_long_rule_pattern_is_422(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    txn = _one_transaction(client, token)

    response = _categorize(client, token, txn["id"], category_id, create_rule=True, rule_pattern="x" * 201)

    assert response.status_code == 422, response.text
    assert "at most 200" in str(response.json()["detail"])
    after = client.get(f"{API}/transactions/{txn['id']}", headers=auth(token)).json()
    assert after["status"] == "uncategorized"


def test_categorize_with_too_complex_rule_pattern_is_422(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    txn = _one_transaction(client, token)

    response = _categorize(client, token, txn["id"], category_id, create_rule=True, rule_pattern=PATHOLOGICAL_COMPILE_PATTERN)

    assert response.status_code == 422, response.text
    assert "Pattern is too complex to compile." in str(response.json()["detail"])
    after = client.get(f"{API}/transactions/{txn['id']}", headers=auth(token)).json()
    assert (after["category_id"], after["status"]) == (None, "uncategorized")
    assert client.get(f"{API}/rules/", headers=auth(token)).json() == []


def test_categorize_with_valid_auto_rule_still_creates_the_rule(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    txn = _one_transaction(client, token)

    response = _categorize(client, token, txn["id"], category_id, create_rule=True, rule_pattern="bakery")

    assert response.status_code == 200, response.text
    assert response.json()["category_id"] == category_id
    rules = client.get(f"{API}/rules/", headers=auth(token)).json()
    assert [r["pattern"] for r in rules] == ["bakery"]

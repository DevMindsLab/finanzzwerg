"""How far a rule write reaches: the inbox by default, everything on request."""
from helpers import API, auth, create_category, list_transactions, upload_csv


def _create_rule(client, token: str, category_id: int, pattern: str = "cof", **params) -> dict:
    r = client.post(
        f"{API}/rules/", headers=auth(token), params=params,
        json={"name": "rule", "pattern": pattern, "category_id": category_id},
    )
    assert r.status_code == 201, r.text
    return r.json()


def _by_description(client, token: str) -> dict:
    return {t["description"]: t for t in list_transactions(client, token)}


def _categorize(client, token: str, txn_id: int, category_id: int) -> None:
    r = client.post(f"{API}/transactions/{txn_id}/categorize", headers=auth(token), json={"category_id": category_id})
    assert r.status_code == 200, r.text


def test_new_rule_keeps_manual_categories_by_default(client, make_user):
    _, token = make_user()
    manual = create_category(client, token, "Manual")["id"]
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "coffee beans"]])
    _categorize(client, token, _by_description(client, token)["coffee"]["id"], manual)

    _create_rule(client, token, auto, pattern="cof")

    txns = _by_description(client, token)
    assert (txns["coffee"]["category_id"], txns["coffee"]["status"]) == (manual, "categorized")
    assert (txns["coffee beans"]["category_id"], txns["coffee beans"]["status"]) == (auto, "categorized")


def test_new_rule_categorizes_uncategorized_transactions_by_default(client, make_user):
    _, token = make_user()
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "bakery"]])

    _create_rule(client, token, auto, pattern="cof")

    txns = _by_description(client, token)
    assert (txns["coffee"]["category_id"], txns["coffee"]["status"]) == (auto, "categorized")
    assert txns["bakery"]["status"] == "uncategorized"


def test_updated_rule_keeps_manual_categories_by_default(client, make_user):
    _, token = make_user()
    manual = create_category(client, token, "Manual")["id"]
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "coffee beans"]])
    _categorize(client, token, _by_description(client, token)["coffee"]["id"], manual)
    rule_id = _create_rule(client, token, auto, pattern="zzz")["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": "cof"})

    assert response.status_code == 200, response.text
    txns = _by_description(client, token)
    assert (txns["coffee"]["category_id"], txns["coffee"]["status"]) == (manual, "categorized")
    assert (txns["coffee beans"]["category_id"], txns["coffee beans"]["status"]) == (auto, "categorized")


def test_apply_mode_all_reapplies_to_categorized_transactions(client, make_user):
    _, token = make_user()
    manual = create_category(client, token, "Manual")["id"]
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "bakery"]])
    _categorize(client, token, _by_description(client, token)["coffee"]["id"], manual)

    _create_rule(client, token, auto, pattern="cof", apply_mode="all")

    txns = _by_description(client, token)
    assert (txns["coffee"]["category_id"], txns["coffee"]["status"]) == (auto, "categorized")
    assert txns["bakery"]["status"] == "uncategorized"


def test_apply_mode_all_leaves_ignored_transactions_alone(client, make_user):
    _, token = make_user()
    manual = create_category(client, token, "Manual")["id"]
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "coffee beans"]])
    coffee = _by_description(client, token)["coffee"]
    _categorize(client, token, coffee["id"], manual)
    r = client.patch(f"{API}/transactions/{coffee['id']}", headers=auth(token), json={"status": "ignored"})
    assert r.status_code == 200, r.text

    _create_rule(client, token, auto, pattern="cof", apply_mode="all")
    response = client.post(f"{API}/rules/apply", headers=auth(token), params={"apply_mode": "all"})

    assert response.json() == {"categorized": 0}
    txns = _by_description(client, token)
    assert (txns["coffee"]["status"], txns["coffee"]["category_id"]) == ("ignored", manual)
    assert (txns["coffee beans"]["status"], txns["coffee beans"]["category_id"]) == ("categorized", auto)


def test_apply_endpoint_defaults_to_inbox_and_returns_categorized_count(client, make_user):
    _, token = make_user()
    manual = create_category(client, token, "Manual")["id"]
    auto = create_category(client, token, "Auto")["id"]
    upload_csv(
        client, token,
        [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "coffee beans"],
         ["2026-11-05", "-9.99", "coffee shop"], ["2026-11-06", "-9.99", "bakery"]],
    )
    _create_rule(client, token, auto, pattern="cof")
    txns = _by_description(client, token)
    _categorize(client, token, txns["coffee shop"]["id"], manual)
    for name in ("coffee", "coffee beans"):  # back into the inbox
        r = client.patch(f"{API}/transactions/{txns[name]['id']}", headers=auth(token), json={"status": "uncategorized", "category_id": None})
        assert r.status_code == 200, r.text

    response = client.post(f"{API}/rules/apply", headers=auth(token))

    assert response.status_code == 200
    assert response.json() == {"categorized": 2}
    txns = _by_description(client, token)
    assert [txns[name]["category_id"] for name in ("coffee", "coffee beans")] == [auto, auto]
    assert (txns["coffee shop"]["category_id"], txns["coffee shop"]["status"]) == (manual, "categorized")
    assert txns["bakery"]["status"] == "uncategorized"


def test_apply_mode_rejects_unknown_value(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Auto")["id"]
    rule_id = _create_rule(client, token, category_id)["id"]
    unknown = {"apply_mode": "everything"}

    create = client.post(
        f"{API}/rules/", headers=auth(token), params=unknown,
        json={"name": "another", "pattern": "cof", "category_id": category_id},
    )
    update = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), params=unknown, json={"pattern": "tea"})
    apply_rules = client.post(f"{API}/rules/apply", headers=auth(token), params=unknown)

    assert create.status_code == 422
    assert update.status_code == 422
    assert apply_rules.status_code == 422
    assert len(client.get(f"{API}/rules/", headers=auth(token)).json()) == 1
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()["pattern"] == "cof"

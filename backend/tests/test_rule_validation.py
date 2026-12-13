"""Input validation on rule writes."""
from helpers import API, auth, create_category


def test_rule_update_rejects_null_category_with_422(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Own")["id"]
    rule_id = client.post(
        f"{API}/rules/", headers=auth(token), json={"name": "r", "pattern": "x", "category_id": category_id}
    ).json()["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"category_id": None})

    assert response.status_code == 422
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()["category_id"] == category_id


def test_rule_for_a_missing_category_is_404(client, make_user):
    _, token = make_user()

    response = client.post(f"{API}/rules/", headers=auth(token), json={"name": "r", "pattern": "x", "category_id": 999999})

    assert response.status_code == 404

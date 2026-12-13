"""Deleting a category that rules point at."""
import itertools

from helpers import auth

_ids = itertools.count(1)


def test_deleting_a_category_that_has_rules_succeeds_and_removes_the_rules(client, make_user):
    _, token = make_user()
    category_id = _category_with_rule(client, token)

    response = client.delete(f"/api/v1/categories/{category_id}", headers=auth(token))

    assert response.status_code == 204
    assert client.get("/api/v1/rules/", headers=auth(token)).json() == []


def test_deleting_a_category_that_has_rules_leaves_other_categories_alone(client, make_user):
    _, token = make_user()
    doomed = _category_with_rule(client, token)
    other = _category_with_rule(client, token)

    response = client.delete(f"/api/v1/categories/{doomed}", headers=auth(token))

    assert response.status_code == 204
    remaining = [r["category"]["id"] for r in client.get("/api/v1/rules/", headers=auth(token)).json()]
    assert remaining == [other]


def _category_with_rule(client, token: str) -> int:
    r = client.post("/api/v1/categories/", headers=auth(token), json={"name": f"Cat {next(_ids)}"})
    assert r.status_code == 201, r.text
    category_id = r.json()["id"]
    r = client.post(
        "/api/v1/rules/",
        headers=auth(token),
        json={"name": "rule", "pattern": f"pattern-{category_id}", "category_id": category_id},
    )
    assert r.status_code == 201, r.text
    return category_id

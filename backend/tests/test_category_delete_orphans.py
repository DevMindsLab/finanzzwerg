"""Transactions whose category is deleted must not fall through the cracks."""
from helpers import API, auth, create_category, list_transactions, upload_csv


def test_categorized_transactions_return_to_the_inbox_when_their_category_is_deleted(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [["2026-11-03", "-10.00", "coffee"], ["2026-11-04", "-20.00", "cinema"]])
    by_description = {t["description"]: t for t in list_transactions(client, token)}
    coffee, cinema = by_description["coffee"], by_description["cinema"]
    category_id = create_category(client, token, "Going out")["id"]
    for txn in (coffee, cinema):
        r = client.post(f"{API}/transactions/{txn['id']}/categorize", headers=auth(token), json={"category_id": category_id})
        assert r.status_code == 200, r.text
    before = {t["description"]: t for t in list_transactions(client, token)}
    assert before["coffee"]["category_id"] == category_id
    assert before["coffee"]["status"] == "categorized"
    assert coffee["id"] not in [t["id"] for t in client.get(f"{API}/transactions/inbox", headers=auth(token)).json()["items"]]
    r = client.patch(f"{API}/transactions/{cinema['id']}", headers=auth(token), json={"status": "ignored"})
    assert r.status_code == 200, r.text

    response = client.delete(f"{API}/categories/{category_id}", headers=auth(token))

    assert response.status_code == 204
    after = {t["description"]: t for t in list_transactions(client, token)}
    assert after["coffee"]["category_id"] is None
    assert after["coffee"]["status"] == "uncategorized"
    assert after["cinema"]["category_id"] is None
    assert after["cinema"]["status"] == "ignored"

    inbox = client.get(f"{API}/transactions/inbox", headers=auth(token)).json()["items"]
    inbox_ids = [t["id"] for t in inbox]
    assert after["coffee"]["id"] in inbox_ids
    assert after["cinema"]["id"] not in inbox_ids

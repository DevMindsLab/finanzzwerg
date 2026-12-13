"""Input validation on profile updates and bulk categorize."""
from helpers import API, auth, create_category


def test_patch_me_rejects_invalid_email(client, make_user):
    email, token = make_user()

    response = client.patch(f"{API}/auth/me", headers=auth(token), json={"email": "not-an-email"})

    assert response.status_code == 422
    assert client.get(f"{API}/auth/me", headers=auth(token)).json()["email"] == email


def test_patch_me_rejects_too_long_email(client, make_user):
    email, token = make_user()
    too_long = "a" * 296 + "@example.com"
    assert len(too_long) == 308

    response = client.patch(f"{API}/auth/me", headers=auth(token), json={"email": too_long})

    assert response.status_code == 422
    assert client.get(f"{API}/auth/me", headers=auth(token)).json()["email"] == email


def test_patch_me_accepts_valid_email(client, make_user):
    _, token = make_user()

    response = client.patch(f"{API}/auth/me", headers=auth(token), json={"email": "new-address@example.org"})

    assert response.status_code == 200
    assert response.json()["email"] == "new-address@example.org"


def test_bulk_categorize_rejects_more_than_1000_ids(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Own")["id"]

    response = client.post(
        f"{API}/transactions/bulk-categorize",
        headers=auth(token),
        json={"transaction_ids": list(range(1, 1002)), "category_id": category_id},
    )

    assert response.status_code == 422


def test_bulk_categorize_accepts_1000_ids(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Own")["id"]

    response = client.post(
        f"{API}/transactions/bulk-categorize",
        headers=auth(token),
        json={"transaction_ids": list(range(1, 1001)), "category_id": category_id},
    )

    assert response.status_code == 200
    assert response.json() == {"updated": 0}

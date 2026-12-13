"""Manual transaction creation (Task 1.7)."""
import pytest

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


def _assert_import_counts_as_duplicate(client, token, created: dict, csv_amount: str) -> None:
    job = upload_csv(client, token, [["2026-02-01", csv_amount, "HashProbe"]])

    assert job["status"] == "completed"
    assert job["duplicate_rows"] == 1
    assert job["processed_rows"] == 0
    matching = [t for t in list_transactions(client, token) if t["description"] == "HashProbe"]
    assert len(matching) == 1
    assert matching[0]["id"] == created["id"]


def test_import_skips_manually_entered_duplicate_with_one_decimal(client, make_user):
    # A JSON number carries no trailing zero; the hash must still be the one
    # the CSV parser computes for the row text "12.50".
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload(date="2026-02-01", amount=12.5, description="HashProbe"))
    assert created.status_code == 201, created.text

    _assert_import_counts_as_duplicate(client, token, created.json(), "12.50")


def test_import_skips_manually_entered_duplicate_with_exponent_amount(client, make_user):
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload(date="2026-02-01", amount="1E+2", description="HashProbe"))
    assert created.status_code == 201, created.text

    _assert_import_counts_as_duplicate(client, token, created.json(), "100.00")


# The huge exponents used to overflow the decimal context inside the bound itself (a 500).
@pytest.mark.parametrize(
    "amount", ["1E+30", "123456789012.00", "1E+1000000", "-1E+1000000", "1e99999999", "9999999999.9999999999999999999", "-9.99999999999999999999999999999E+9"]
)
def test_manual_amount_above_the_column_limit_is_422(client, make_user, amount):
    # Numeric(12,2) overflows at the database, which would surface as a 500.
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload(amount=amount))

    assert r.status_code == 422, r.text
    assert "Amount must be below 9999999999.99." in r.text
    assert list_transactions(client, token) == []


@pytest.mark.parametrize("amount", ["9999999999.99", "-9999999999.99"])
def test_manual_amount_just_inside_the_column_is_accepted(client, make_user, amount):
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload(amount=amount))

    assert r.status_code == 201, r.text
    assert r.json()["amount"] == amount


def test_manual_amount_below_every_precision_is_refused_as_zero(client, make_user):
    # 1E-1000027 slips past decimal_places; it is 0.00 at two decimals and the
    # manual schema refuses zero. It must never reach PostgreSQL as-is (a 500).
    _, token = make_user()

    r = client.post(URL, headers=auth(token), json=_payload(amount="1E-1000027"))

    assert r.status_code == 422, r.text
    assert "zero" in r.text
    assert list_transactions(client, token) == []


def test_update_amount_below_every_precision_is_refused_as_zero(client, make_user):
    # 1E-1000027 slips past decimal_places; it is 0.00 at two decimals, and PATCH
    # refuses zero exactly like the create path, on the stored value.
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    r = client.patch(f"{URL}{created['id']}", headers=auth(token), json={"amount": "1E-1000027"})

    assert r.status_code == 422, r.text
    assert "Amount must not be zero." in r.text
    assert client.get(f"{URL}{created['id']}", headers=auth(token)).json() == created


def test_update_refuses_zero_amount_like_the_create_path(client, make_user):
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    r = client.patch(f"{URL}{created['id']}", headers=auth(token), json={"amount": "0.00"})

    assert r.status_code == 422, r.text
    assert "Amount must not be zero." in r.text
    assert client.get(f"{URL}{created['id']}", headers=auth(token)).json() == created


@pytest.mark.parametrize(
    "amount",
    ["0.001", "0.005", "-0.005", "5E-3", "2.5E-2"],
    ids=["thousandth", "half-a-cent", "negative-half-a-cent", "half-a-cent-exponent", "two-and-a-half-cents"],
)
def test_update_refuses_more_than_two_decimal_places_before_any_rounding(client, make_user, amount):
    # 0.005 never reaches the rounding, whatever its notation: the two-decimal
    # rule of the column refuses it first, like the create path does. (Only an
    # exponent of 1E-1000027 or more slips past that rule; see the test above.)
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    r = client.patch(f"{URL}{created['id']}", headers=auth(token), json={"amount": amount})

    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "decimal_max_places"
    assert client.get(f"{URL}{created['id']}", headers=auth(token)).json() == created


@pytest.mark.parametrize("amount", ["1E+30", "1E+1000000", 10000000000.0, "9999999999.9999999999999999999"])
def test_update_amount_above_the_column_limit_is_422(client, make_user, amount):
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    r = client.patch(f"{URL}{created['id']}", headers=auth(token), json={"amount": amount})

    assert r.status_code == 422, r.text
    assert "Amount must be below 9999999999.99." in r.text
    assert client.get(f"{URL}{created['id']}", headers=auth(token)).json() == created


@pytest.mark.parametrize(
    "field, value, csv_row",
    [
        pytest.param("description", "Tea", ["2026-01-05", "-12.50", "Tea"], id="description"),
        pytest.param("amount", "-13.00", ["2026-01-05", "-13.00", "Coffee"], id="amount"),
        # A JSON number carries no trailing zeros: the hash is made of the quantised stored amount.
        pytest.param("amount", 100, ["2026-01-05", "100.00", "Coffee"], id="amount-as-json-number"),
        pytest.param("date", "2026-02-05", ["2026-02-05", "-12.50", "Coffee"], id="date"),
    ],
)
def test_edited_manual_transaction_counts_as_duplicate_of_its_edited_row(client, make_user, field, value, csv_row):
    # The hash follows the edit of date, amount or description, so a later import
    # of the row as it reads now is skipped.
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    edited = client.patch(f"{URL}{created['id']}", headers=auth(token), json={field: value})
    assert edited.status_code == 200, edited.text
    job = upload_csv(client, token, [csv_row])

    assert job["status"] == "completed"
    assert job["duplicate_rows"] == 1
    assert job["processed_rows"] == 0
    assert [t["id"] for t in list_transactions(client, token)] == [created["id"]]


def test_edited_manual_transaction_no_longer_matches_its_original_row(client, make_user):
    _, token = make_user()
    created = client.post(URL, headers=auth(token), json=_payload()).json()

    assert client.patch(f"{URL}{created['id']}", headers=auth(token), json={"description": "Tea"}).status_code == 200
    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])

    assert job["status"] == "completed"
    assert job["duplicate_rows"] == 0
    assert job["processed_rows"] == 1
    assert sorted(t["description"] for t in list_transactions(client, token)) == ["Coffee", "Tea"]


def test_edited_imported_transaction_keeps_its_hash_for_the_next_import(client, make_user):
    # Whatever is edited on an imported row, a re-import of the same file still skips it.
    _, token = make_user()
    upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])
    txn_id = list_transactions(client, token)[0]["id"]

    assert client.patch(f"{URL}{txn_id}", headers=auth(token), json={"description": "Tea"}).status_code == 200
    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])

    assert job["status"] == "completed"
    assert job["duplicate_rows"] == 1
    assert job["processed_rows"] == 0
    assert [t["description"] for t in list_transactions(client, token)] == ["Tea"]

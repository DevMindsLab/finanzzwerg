"""Read extensions for the transaction list: sorting, raw data, export (Task 1.6)."""
import csv
import io
import json
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import event

from app.database import engine
from app.main import app
from helpers import auth, create_category, list_transactions, upload_csv

API = "/api/v1"
LIST_URL = f"{API}/transactions"
EXPORT_URL = f"{API}/transactions/export"

# Documented CSV column order of the export (fixed).
EXPORT_COLUMNS = ["id", "date", "amount", "description", "category_id", "status", "raw_data"]

# Uploaded in this order, so the ids run 1..6.
SORT_ROWS = [
    ["2026-01-03", "-30.00", "Rent"],
    ["2026-01-01", "100.00", "Salary"],
    ["2026-01-02", "-5.00", "Coffee"],
    ["2026-01-04", "-1.00", "Apple"],
    ["2026-01-02", "-2.00", "Tea"],
    ["2026-01-05", "-5.00", "Bus"],
]


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"sort": "date"}, ["Salary", "Tea", "Coffee", "Rent", "Apple", "Bus"]),  # equal dates keep id desc
        ({"sort": "amount"}, ["Rent", "Bus", "Coffee", "Tea", "Apple", "Salary"]),  # biggest expense first
        ({"sort": "description"}, ["Apple", "Bus", "Coffee", "Rent", "Salary", "Tea"]),
        ({"sort": "id"}, ["Rent", "Salary", "Coffee", "Apple", "Tea", "Bus"]),
        ({"sort": "id:desc"}, ["Bus", "Tea", "Apple", "Coffee", "Salary", "Rent"]),
        ({}, ["Bus", "Apple", "Rent", "Tea", "Coffee", "Salary"]),  # no parameter: the date:desc default
    ],
)
def test_bare_sort_field_sorts_ascending(client, make_user, params, expected):
    _, token = make_user()
    upload_csv(client, token, SORT_ROWS)

    r = client.get(LIST_URL, headers=auth(token), params=params)

    assert r.status_code == 200, r.text
    assert [item["description"] for item in r.json()["items"]] == expected


def test_sort_by_amount_asc(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [
        ["2026-01-01", "-30.00", "Rent"],
        ["2026-01-02", "-5.00", "Coffee"],
        ["2026-01-03", "100.00", "Salary"],
    ])

    r = client.get(LIST_URL, headers=auth(token), params={"sort": "amount:asc"})

    assert r.status_code == 200, r.text
    amounts = [item["amount"] for item in r.json()["items"]]
    assert amounts == ["-30.00", "-5.00", "100.00"]


def test_sort_by_description_desc_is_case_insensitive(client, make_user):
    # Dates are chosen so the default (date desc) order differs from the
    # requested order, and the case mix separates case-insensitive from
    # byte-wise ordering ("apple" sorts after "Cherry" byte-wise).
    _, token = make_user()
    upload_csv(client, token, [
        ["2026-01-01", "-1.00", "Banana"],
        ["2026-01-02", "-1.00", "apple"],
        ["2026-01-03", "-1.00", "Cherry"],
    ])

    r = client.get(LIST_URL, headers=auth(token), params={"sort": "description:desc"})

    assert r.status_code == 200, r.text
    descriptions = [item["description"] for item in r.json()["items"]]
    assert descriptions == ["Cherry", "Banana", "apple"]


def test_sort_rejects_unknown_field(client, make_user):
    _, token = make_user()

    r = client.get(LIST_URL, headers=auth(token), params={"sort": "foo"})

    assert r.status_code == 422, r.text


def test_raw_data_only_on_request(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])

    listed = list_transactions(client, token)
    assert all("raw_data" not in item for item in listed)

    r = client.get(LIST_URL, headers=auth(token), params={"include_raw": "true"})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert all(item["raw_data"] is not None for item in items)
    assert items[0]["raw_data"]["description"] == "Coffee"


def _dereference(schema: dict) -> dict:
    """Follow a #/components/schemas/<name> reference; inline schemas pass through."""
    if "$ref" in schema:
        schema = app.openapi()["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]]
    return schema


def _parameter(operation: dict, name: str) -> dict:
    return next(p for p in operation["parameters"] if p["name"] == name)


def test_openapi_documents_raw_data_for_the_list():
    operation = app.openapi()["paths"][f"{LIST_URL}/"]["get"]
    response = operation["responses"]["200"]
    list_schema = _dereference(response["content"]["application/json"]["schema"])
    item_schema = _dereference(list_schema["properties"]["items"]["items"])

    assert "raw_data" in item_schema["properties"]
    assert "raw_data" in _parameter(operation, "include_raw")["description"]


def test_list_item_carries_the_same_fields_as_the_single_response(client, make_user):
    # The list is served with response_model_exclude_unset (for raw_data); no
    # other field, defaulted or nested, may disappear from a list item.
    _, token = make_user()
    category = create_category(client, token, "Food")
    created = client.post(
        f"{API}/transactions/",
        headers=auth(token),
        json={"date": "2026-01-05", "amount": "-12.50", "description": "Coffee", "category_id": category["id"]},
    )
    assert created.status_code == 201, created.text
    upload_csv(client, token, [["2026-01-06", "100.00", "Salary"]])
    imported = [t for t in list_transactions(client, token) if t["description"] == "Salary"][0]
    single = client.get(f"{API}/transactions/{imported['id']}", headers=auth(token))
    assert single.status_code == 200, single.text

    assert {t["id"]: t for t in list_transactions(client, token)} == {
        created.json()["id"]: created.json(),
        imported["id"]: single.json(),
    }


def test_export_csv_has_header_and_rows(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [
        ["2026-01-05", "-12.50", "Coffee"],
        ["2026-01-06", "100.00", "Salary"],
    ])

    # Anything but json|csv answers 422.
    assert client.get(EXPORT_URL, headers=auth(token), params={"format": "xml"}).status_code == 422

    r = client.get(EXPORT_URL, headers=auth(token))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    text = r.content.decode("utf-8")
    assert not text.startswith("\ufeff")  # UTF-8 without BOM
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == EXPORT_COLUMNS
    assert len(rows) == 3  # header + 2 transactions
    by_description = {row[3]: row for row in rows[1:]}
    coffee = by_description["Coffee"]
    assert coffee[1] == "2026-01-05"  # ISO date
    assert coffee[2] == "-12.50"  # decimal point, signed amount
    assert coffee[4] == ""  # no category
    assert json.loads(coffee[6])["description"] == "Coffee"  # raw_data as JSON text
    assert by_description["Salary"][2] == "100.00"


def test_export_json_matches_the_list(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]])

    r = client.get(EXPORT_URL, headers=auth(token), params={"format": "json"})
    assert r.status_code == 200, r.text
    exported = {item["id"]: item for item in r.json()}
    listed = {item["id"]: item for item in list_transactions(client, token)}

    assert set(exported) == set(listed)
    for txn_id, item in listed.items():
        base = {k: v for k, v in exported[txn_id].items() if k != "raw_data"}
        assert base == item
        assert exported[txn_id]["raw_data"] is not None


def test_export_refuses_above_cap(client, make_user, monkeypatch):
    _, token = make_user()
    upload_csv(client, token, [
        ["2026-01-05", "-1.00", "A"],
        ["2026-01-06", "-1.00", "B"],
        ["2026-01-07", "-1.00", "C"],
    ])
    monkeypatch.setattr("app.api.v1.transactions.EXPORT_ROW_LIMIT", 2, raising=False)

    r = client.get(EXPORT_URL, headers=auth(token))

    assert r.status_code == 413, r.text
    assert r.json()["detail"] == "Export exceeds the limit of 2 rows. Narrow the filter."


def test_export_route_is_not_captured_by_id_route(client, make_user):
    _, token = make_user()

    r = client.get(EXPORT_URL, headers=auth(token))

    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")


@contextmanager
def _select_statements() -> Iterator[list[str]]:
    """SELECT statements the application engine runs inside the block."""
    statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _record)


def test_export_json_loads_categories_eagerly(client, make_user):
    # Three distinct categories: a lazy load would cost one SELECT per category.
    _, token = make_user()
    categories = [create_category(client, token, name) for name in ("Food", "Rent", "Fun")]
    upload_csv(client, token, [[f"2026-01-0{i}", "-1.00", f"Row {i}"] for i in range(1, 7)])
    ids = [t["id"] for t in list_transactions(client, token)]
    for n, category in enumerate(categories):
        r = client.post(
            f"{API}/transactions/bulk-categorize",
            headers=auth(token),
            json={"transaction_ids": ids[n::3], "category_id": category["id"]},
        )
        assert r.status_code == 200, r.text

    # The CSV path never touches the category: the JSON path must not need more queries.
    with _select_statements() as csv_statements:
        assert client.get(EXPORT_URL, headers=auth(token)).status_code == 200
    with _select_statements() as json_statements:
        assert client.get(EXPORT_URL, headers=auth(token), params={"format": "json"}).status_code == 200

    assert len(json_statements) == len(csv_statements)


def test_openapi_documents_the_export_responses():
    responses = app.openapi()["paths"][EXPORT_URL]["get"]["responses"]

    assert set(responses["200"]["content"]) == {"application/json", "text/csv"}
    assert responses["200"]["content"]["application/json"]["schema"]["items"] == {
        "$ref": "#/components/schemas/TransactionResponseWithRaw"
    }
    assert responses["413"]["content"]["application/json"]["example"] == {
        "detail": "Export exceeds the limit of 50000 rows. Narrow the filter."
    }

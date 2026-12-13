"""Analytics: spending breakdowns and recurring payment detection."""
from datetime import date
from decimal import Decimal

from helpers import API, auth, create_category, list_transactions, upload_csv


def _first_of_month(months_back: int) -> date:
    """First day of the month `months_back` months before the current one (0 = current month)."""
    year, month0 = divmod(date.today().year * 12 + date.today().month - 1 - months_back, 12)
    return date(year, month0 + 1, 1)


def _spending(client, token: str, params: dict | None = None) -> list[dict]:
    r = client.get(f"{API}/analytics/spending", headers=auth(token), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _recurring(client, token: str, params: dict | None = None) -> list[dict]:
    r = client.get(f"{API}/analytics/recurring", headers=auth(token), params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _set_ignored(client, token: str, txn_id: int) -> None:
    r = client.patch(f"{API}/transactions/{txn_id}", headers=auth(token), json={"status": "ignored"})
    assert r.status_code == 200, r.text


# ── Spending ─────────────────────────────────────────────────────────────────


def test_spending_by_category_excludes_ignored(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Analyticstest")["id"]
    upload_csv(client, token, [
        ["2026-01-05", "-50.00", "kept"],
        ["2026-01-06", "-30.00", "kept too"],
        ["2026-01-07", "-20.00", "to be ignored"],
        ["2026-01-08", "-10.00", "never categorized"],
    ])
    txns = {t["description"]: t for t in list_transactions(client, token)}
    for name in ("kept", "kept too"):
        r = client.post(
            f"{API}/transactions/{txns[name]['id']}/categorize",
            headers=auth(token),
            json={"category_id": category_id},
        )
        assert r.status_code == 200, r.text
    _set_ignored(client, token, txns["to be ignored"]["id"])

    entries = _spending(client, token)

    assert [(e["key"], Decimal(str(e["total"])), e["count"]) for e in entries] == [
        (str(category_id), Decimal("-80.00"), 2),
        ("uncategorized", Decimal("-10.00"), 1),
    ]
    assert entries[0]["label"] == "Analyticstest"
    assert entries[1]["label"] == "Uncategorized"


def test_spending_by_month_matches_dashboard(client, make_user):
    _, token = make_user()
    first = _first_of_month(0)
    upload_csv(client, token, [
        [first.isoformat(), "-30.00", "expense"],
        [first.isoformat(), "80.00", "salary"],
    ])

    entries = _spending(client, token, {"group_by": "month"})
    dashboard = client.get(f"{API}/dashboard/", headers=auth(token)).json()

    assert len(entries) == 1
    assert entries[0]["key"] == f"{first.year}-{first.month:02d}"
    assert Decimal(str(entries[0]["total"])) == Decimal(str(dashboard["current_month"]["balance"]))
    assert entries[0]["count"] == dashboard["current_month"]["transaction_count"]


def test_spending_filters_by_type_and_date(client, make_user):
    _, token = make_user()
    first = _first_of_month(0)
    mid = min(date.today(), first.replace(day=15))
    upload_csv(client, token, [
        [first.isoformat(), "100.00", "salary"],
        [mid.isoformat(), "-40.00", "recent expense"],
        [_first_of_month(1).isoformat(), "-60.00", "old expense"],
    ])

    income = _spending(client, token, {"transaction_type": "income"})
    assert [Decimal(str(e["total"])) for e in income] == [Decimal("100.00")]

    recent_expense = _spending(client, token, {
        "transaction_type": "expense",
        "date_from": mid.isoformat(),
        "date_to": date.today().isoformat(),
    })
    assert [Decimal(str(e["total"])) for e in recent_expense] == [Decimal("-40.00")]


def test_spending_rejects_unknown_group_by(client, make_user):
    _, token = make_user()

    r = client.get(f"{API}/analytics/spending", headers=auth(token), params={"group_by": "week"})
    assert r.status_code == 422, r.text

    r = client.get(f"{API}/analytics/spending", headers=auth(token), params={"transaction_type": "both"})
    assert r.status_code == 422, r.text


def test_spending_by_description_trims(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [
        ["2026-01-05", "-10.00", "  coffee  "],
        ["2026-01-06", "-5.00", "coffee"],
    ])

    entries = _spending(client, token, {"group_by": "description"})

    assert len(entries) == 1
    assert entries[0]["key"] == entries[0]["label"] == "coffee"
    assert Decimal(str(entries[0]["total"])) == Decimal("-15.00")
    assert entries[0]["count"] == 2


# ── Recurring ────────────────────────────────────────────────────────────────


def _rent_rows(months_back: list[int], description: str = "Miete Wohnung", amount: str = "-1200.00") -> list[list[str]]:
    return [[_first_of_month(m).isoformat(), amount, description] for m in months_back]


def test_recurring_finds_rent(client, make_user):
    _, token = make_user()
    upload_csv(client, token, _rent_rows([0, 1, 2, 3, 4]) + _rent_rows([5], "Miete Wohnung 2026"))
    upload_csv(client, token, [
        [_first_of_month(0).replace(day=10).isoformat(), "-250.00", "Einmaliger Kauf"],
    ])

    results = _recurring(client, token)

    assert len(results) == 1
    entry = results[0]
    assert entry["description"] == "Miete Wohnung"
    assert entry["normalized_description"] == "miete wohnung"
    assert Decimal(str(entry["median_amount"])) == Decimal("-1200.00")
    assert entry["occurrences"] == 6
    assert entry["first_date"] == _first_of_month(5).isoformat()
    assert entry["last_date"] == _first_of_month(0).isoformat()
    assert 28 <= entry["average_interval_days"] <= 32


def test_recurring_tolerates_one_missed_month(client, make_user):
    _, token = make_user()
    upload_csv(client, token, _rent_rows([5, 4, 3, 1, 0]))  # month 2 skipped

    results = _recurring(client, token)

    assert len(results) == 1
    assert results[0]["occurrences"] == 5
    assert Decimal(str(results[0]["median_amount"])) == Decimal("-1200.00")


def test_recurring_ignores_one_off_purchases(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [
        [_first_of_month(2).isoformat(), "-899.00", "Laptop"],
        [_first_of_month(1).isoformat(), "-450.00", "Fahrrad"],
        [_first_of_month(0).isoformat(), "-120.00", "Kleidung"],
    ])

    assert _recurring(client, token) == []


def test_recurring_rejects_out_of_range_parameters(client, make_user):
    _, token = make_user()

    for params in (
        {"months": 0},
        {"months": 121},
        {"min_occurrences": 1},
        {"min_occurrences": 61},
    ):
        r = client.get(f"{API}/analytics/recurring", headers=auth(token), params=params)
        assert r.status_code == 422, (params, r.text)

"""Dashboard history: the last twelve months, oldest first, only months with data."""
from datetime import date

from helpers import API, auth, upload_csv


def _first_of_month(months_back: int) -> date:
    """First day of the month `months_back` months before the current one (0 = current month)."""
    year, month0 = divmod(date.today().year * 12 + date.today().month - 1 - months_back, 12)
    return date(year, month0 + 1, 1)


def _history(client, token: str) -> list[tuple[int, int]]:
    history = client.get(f"{API}/dashboard/", headers=auth(token)).json()["monthly_history"]
    return [(entry["year"], entry["month"]) for entry in history]


def test_history_covers_the_last_12_months(client, make_user):
    _, token = make_user()
    months = [_first_of_month(n) for n in reversed(range(15))]  # oldest first, ending with the current month
    upload_csv(client, token, [[first.isoformat(), "-1.00", f"expense {first:%Y-%m}"] for first in months])

    history = _history(client, token)

    assert len(history) == 12
    assert history[-1] == (date.today().year, date.today().month)
    assert history[0] == ((months[3].year, months[3].month))
    assert history == [(first.year, first.month) for first in months[-12:]]


def test_history_ends_with_the_current_month_despite_future_dated_transactions(client, make_user):
    _, token = make_user()
    months = [_first_of_month(n) for n in reversed(range(12))]
    next_month = _first_of_month(-1)
    upload_csv(client, token, [[first.isoformat(), "-1.00", f"expense {first:%Y-%m}"] for first in months + [next_month]])

    history = _history(client, token)

    assert len(history) == 12
    assert history[-1] == (date.today().year, date.today().month)

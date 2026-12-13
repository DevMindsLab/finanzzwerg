"""Shared request helpers for the API tests."""
from __future__ import annotations

import csv
import io

API = "/api/v1"


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_category(client, token: str, name: str) -> dict:
    r = client.post(f"{API}/categories/", headers=auth(token), json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()


def upload_csv(client, token: str, rows: list[list[str]], filename: str = "export.csv", headers: dict | None = None) -> dict:
    """Upload a CSV with the default profile (date, amount, description) and return the finished job.

    TestClient executes background tasks before the POST returns, so the job is in
    its final state here. `headers` replaces the default Authorization-only headers.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(("date", "amount", "description"))
    writer.writerows(rows)
    r = client.post(
        f"{API}/imports/upload",
        headers=headers or auth(token),
        files={"file": (filename, buf.getvalue().encode(), "text/csv")},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["id"]
    return client.get(f"{API}/imports/{job_id}", headers=auth(token)).json()


def list_transactions(client, token: str) -> list[dict]:
    r = client.get(f"{API}/transactions/", headers=auth(token), params={"page_size": 200})
    assert r.status_code == 200, r.text
    return r.json()["items"]

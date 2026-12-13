"""The import job must never be left in `processing` when the pipeline fails."""
from sqlalchemy import text

from app.services.transaction_service import transaction_service
from helpers import auth, list_transactions, upload_csv


def test_job_is_marked_failed_when_a_database_error_hits_the_pipeline(client, make_user, monkeypatch):
    _, token = make_user()

    def broken_create_batch(db, items):
        # Puts the session into the "transaction aborted" state, like any
        # failed INSERT/UPDATE would.
        db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(transaction_service, "create_batch", broken_create_batch)

    job = upload_csv(client, token, [["2026-11-03", "-10.00", "coffee"]])

    assert job["status"] == "failed"
    assert job["completed_at"] is not None
    assert job["error_message"]
    # The job stays readable afterwards.
    stored = client.get(f"/api/v1/imports/{job['id']}", headers=auth(token))
    assert stored.status_code == 200
    assert stored.json()["status"] == "failed"


def test_job_survives_an_oversized_error_message(client, make_user):
    _, token = make_user()
    long_date = "not-a-date-" + "x" * 400

    job = upload_csv(
        client,
        token,
        [[long_date, "-10.00", "a"], [long_date, "-20.00", "b"], [long_date, "-30.00", "c"]],
    )

    assert job["status"] == "failed"
    assert "cannot parse date" in job["error_message"]
    assert len(job["error_message"]) == 1000  # the uncapped text is ~1310 chars: the cap engaged


def test_job_completes_with_a_row_error_message(client, make_user):
    _, token = make_user()

    job = upload_csv(client, token, [["2026-11-03", "-10.00", "coffee"], ["2026-11-04", "12.34.56", "broken"]])

    assert job["status"] == "completed"
    assert job["processed_rows"] == 1
    assert "cannot parse amount" in job["error_message"]
    assert [t["description"] for t in list_transactions(client, token)] == ["coffee"]

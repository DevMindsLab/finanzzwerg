"""Duplicate detection inside one import file."""
from helpers import list_transactions, upload_csv

ROW = ["2026-01-05", "-12.50", "Coffee"]
OTHER_ROW = ["2026-01-06", "-3.00", "Bread"]


def test_identical_rows_in_one_file_count_as_duplicates(client, make_user):
    _, token = make_user()

    job = upload_csv(client, token, [ROW, ROW, OTHER_ROW])

    assert job["status"] == "completed"
    assert job["processed_rows"] == 2
    assert job["duplicate_rows"] == 1
    assert len(list_transactions(client, token)) == 2


def test_reupload_of_the_same_file_counts_all_rows_as_duplicates(client, make_user):
    _, token = make_user()
    upload_csv(client, token, [ROW, ROW, OTHER_ROW])

    job = upload_csv(client, token, [ROW, ROW, OTHER_ROW])

    assert job["status"] == "completed"
    assert job["processed_rows"] == 0
    assert job["duplicate_rows"] == 3
    assert len(list_transactions(client, token)) == 2

"""The upload keeps the file's name for the import history, never a path."""
from helpers import API, auth, upload_csv


def test_upload_stores_only_the_file_name(client, make_user):
    _, token = make_user()

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]], filename="../../etc/evil.csv")

    assert job["filename"] == "evil.csv"
    listed = client.get(f"{API}/imports/", headers=auth(token)).json()
    assert [entry["filename"] for entry in listed] == ["evil.csv"]


def test_upload_strips_windows_separators_too(client, make_user):
    # A browser on Windows may send a full path with backslashes.
    _, token = make_user()

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]], filename="C:\\Users\\kim\\export.csv")

    assert job["filename"] == "export.csv"

"""The upload keeps the file's name for the import history, never a path."""
from helpers import API, auth, upload_csv


def test_upload_stores_only_the_file_name(client, make_user):
    _, token = make_user()

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]], filename="../../etc/evil.csv")

    assert job["filename"] == "evil.csv"
    listed = client.get(f"{API}/imports/", headers=auth(token)).json()
    assert [entry["filename"] for entry in listed] == ["evil.csv"]


def test_upload_strips_windows_separators_too(client, make_user):
    # A client may send a relative path with backslashes, which the multipart
    # parser leaves alone (it only strips drive letters and UNC prefixes).
    _, token = make_user()

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]], filename="bank\\2026\\export.csv")

    assert job["filename"] == "export.csv"


def test_upload_cuts_an_overlong_file_name_to_the_column(client, make_user):
    # import_jobs.filename holds 255 characters; a longer name would fail at the insert.
    _, token = make_user()

    job = upload_csv(client, token, [["2026-01-05", "-12.50", "Coffee"]], filename="x" * 400 + ".csv")

    assert job["filename"] == "x" * 255

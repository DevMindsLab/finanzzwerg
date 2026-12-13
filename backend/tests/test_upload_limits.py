"""The upload size limit holds while the request body is read, not after buffering it."""
from tempfile import SpooledTemporaryFile

import pytest
from starlette.formparsers import MultiPartParser

from app.config import settings
from helpers import API, auth, list_transactions

MB = 1024 * 1024


@pytest.fixture(autouse=True)
def one_megabyte_limit(monkeypatch):
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)


@pytest.fixture
def multipart_parse(monkeypatch):
    """Log entering and returning from MultiPartParser.parse.

    The parser writes to the upload, it does not read it, so the observable
    boundary is the outcome of parse(): a body cut off by the limit leaves
    the parser entered but never returned.
    """
    events: list[str] = []
    original = MultiPartParser.parse

    async def parse(self):
        events.append("entered")
        form = await original(self)
        events.append("returned")
        return form

    monkeypatch.setattr(MultiPartParser, "parse", parse)
    return events


@pytest.fixture
def file_reads(monkeypatch):
    """Log every read of the upload's spooled file as (requested size, bytes returned).

    The limit is about memory, so the observable behaviour is how much of the
    file the endpoint pulls and in which portions; the log is that boundary.
    The endpoint reads the file synchronously (UploadFile.file, a
    SpooledTemporaryFile) in the threadpool, so the log hooks that file's read.
    """
    calls: list[tuple[int, int]] = []
    original = SpooledTemporaryFile.read

    def read(self, *args):
        chunk = original(self, *args)
        calls.append((args[0] if args else -1, len(chunk)))
        return chunk

    monkeypatch.setattr(SpooledTemporaryFile, "read", read)
    return calls


def _csv_of_size(size: int) -> bytes:
    """CSV of exactly `size` bytes; the last row's description absorbs the remainder."""
    header = b"date,amount,description\r\n"
    row = b"2026-01-01,10.00," + b"x" * 493 + b"\r\n"
    rows, extra = divmod(size - len(header), len(row))
    content = header + row * rows
    if extra:
        content = content[:-2] + b"x" * extra + b"\r\n"
    assert len(content) == size
    return content


def _upload(client, token, content, headers=None):
    return client.post(
        f"{API}/imports/upload",
        headers={**auth(token), **(headers or {})},
        files={"file": ("export.csv", content, "text/csv")},
    )


def test_oversized_upload_is_413(client, make_user):
    _, token = make_user()

    response = _upload(client, token, _csv_of_size(3 * MB // 2))

    assert response.status_code == 413
    assert response.json()["detail"] == "File exceeds the 1 MB limit."
    assert client.get(f"{API}/imports/", headers=auth(token)).json() == []


def test_oversized_upload_with_understated_content_length_is_413_after_the_limit(client, make_user, file_reads):
    _, token = make_user()
    # Small enough to pass the body size middleware, so only the chunked read
    # can catch the file: the declared length lies.
    content = _csv_of_size(3 * MB // 2)

    response = _upload(client, token, content, headers={"Content-Length": "1"})

    assert response.status_code == 413
    assert response.json()["detail"] == "File exceeds the 1 MB limit."
    assert client.get(f"{API}/imports/", headers=auth(token)).json() == []
    # Never one unbounded read, never past the limit plus one chunk.
    assert file_reads
    assert all(0 < size <= MB for size, _ in file_reads)
    assert sum(returned for _, returned in file_reads) <= MB + max(size for size, _ in file_reads)


def test_upload_at_the_limit_is_accepted(client, make_user):
    _, token = make_user()
    content = _csv_of_size(MB)

    response = _upload(client, token, content)

    assert response.status_code == 202
    jobs = client.get(f"{API}/imports/", headers=auth(token)).json()
    assert len(jobs) == 1
    assert jobs[0]["total_rows"] == content.count(b"\r\n") - 1


def test_upload_larger_than_the_multipart_field_default_still_imports(client, make_user, monkeypatch):
    """A file well above Starlette's 1 MB default for a single multipart field imports.

    Starlette (>= 0.47) caps every non-file form field at 1 MB in `request.form()`.
    The CSV travels as a file part, which that cap does not touch, so the upload
    is bound only by MAX_UPLOAD_SIZE_MB.
    """
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 5)
    _, token = make_user()
    content = _csv_of_size(3 * MB)

    response = _upload(client, token, content)

    assert response.status_code == 202, response.text
    job = client.get(f"{API}/imports/{response.json()['id']}", headers=auth(token)).json()
    assert job["status"] == "completed"
    # Every row of the whole file was parsed: nothing was cut off on the way in.
    assert job["total_rows"] == content.count(b"\r\n") - 1
    # _csv_of_size repeats one row, so the deduplicator keeps only the distinct ones.
    assert job["processed_rows"] + job["duplicate_rows"] == job["total_rows"]
    assert job["processed_rows"] > 0
    assert job["error_message"] is None
    assert len(list_transactions(client, token)) == job["processed_rows"]


def test_upload_one_byte_over_the_limit_is_413(client, make_user, file_reads):
    _, token = make_user()
    # The header check leaves room for the multipart envelope, so one byte over
    # the limit is a job for the chunked read alone.
    response = _upload(client, token, _csv_of_size(MB + 1))

    assert response.status_code == 413
    assert response.json()["detail"] == "File exceeds the 1 MB limit."
    assert file_reads, "rejected while reading, not by the Content-Length check"
    assert sum(returned for _, returned in file_reads) == MB + 1
    assert client.get(f"{API}/imports/", headers=auth(token)).json() == []


def test_declared_content_length_over_limit_is_413_without_reading(client, make_user, file_reads):
    _, token = make_user()

    response = _upload(client, token, _csv_of_size(1024), headers={"Content-Length": str(50 * MB)})

    assert response.status_code == 413
    assert response.json()["detail"] == "File exceeds the 1 MB limit."
    assert file_reads == []
    assert client.get(f"{API}/imports/", headers=auth(token)).json() == []


def test_oversized_body_is_rejected_before_the_multipart_parser_runs(client, make_user, multipart_parse):
    _, token = make_user()

    response = _upload(client, token, _csv_of_size(3 * MB))

    assert response.status_code == 413, response.text
    assert response.json()["detail"] == "Request body exceeds the 1 MB limit."
    # Entered, never returned: the parser was cut off mid-stream instead of
    # buffering the whole body. A "returned" would mean the body got through.
    assert multipart_parse == ["entered"]
    assert client.get(f"{API}/imports/", headers=auth(token)).json() == []


def test_body_limit_413_keeps_cors_headers(client, make_user):
    _, token = make_user()
    # The middleware sits inside CORSMiddleware, so a browser gets to read the 413.
    response = _upload(client, token, _csv_of_size(3 * MB), headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body exceeds the 1 MB limit."
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"


def test_body_limit_allows_ordinary_json_bodies(client, make_user):
    _, token = make_user()

    response = client.post(f"{API}/categories/", headers=auth(token), json={"name": "Hobbies"})

    assert response.status_code == 201
    assert response.json()["name"] == "Hobbies"


def test_body_limit_ignores_get_requests(client):
    response = client.get("/health")

    assert response.status_code == 200


def test_delete_body_is_limited_too(client):
    # DELETE /auth/me takes a JSON body and FastAPI buffers it before the
    # CurrentUser dependency runs, so without the limit an anonymous client
    # could push an unbounded body into memory.
    response = client.request("DELETE", f"{API}/auth/me", json={"password": "x" * (3 * MB)})

    assert response.status_code == 413, response.text
    assert response.json()["detail"] == "Request body exceeds the 1 MB limit."

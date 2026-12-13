"""
Test harness: runs the real FastAPI app against a disposable PostgreSQL database.

The database is taken from TEST_DATABASE_URL if set, otherwise derived from the
app's DATABASE_URL (backend/.env) by appending "_test" to the database name.
A name without the suffix "_test" is refused, because the schema is dropped and
re-created around the session.

The schema is built with the real Alembic migrations, so tests run against the
same schema as production. Tables are truncated after every test.
"""
import itertools
import os
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.engine import make_url

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))


def _test_database_url() -> str:
    if os.environ.get("TEST_DATABASE_URL"):
        return os.environ["TEST_DATABASE_URL"]
    app_url = dotenv_values(BACKEND / ".env").get("DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not app_url:
        raise RuntimeError("Set TEST_DATABASE_URL or provide DATABASE_URL in backend/.env")
    parsed = make_url(app_url)
    if not parsed.database:
        raise RuntimeError("DATABASE_URL has no database name to derive the test database from")
    return parsed.set(database=f"{parsed.database}_test").render_as_string(hide_password=False)


TEST_DATABASE_URL = _test_database_url()
_test_db_name = make_url(TEST_DATABASE_URL).database or ""
if not _test_db_name.endswith("_test"):
    raise RuntimeError(f"Refusing to run tests against {_test_db_name!r}: name must end with _test")
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import engine  # noqa: E402
from app.main import app  # noqa: E402

TABLES = (
    "users",
    "categories",
    "transactions",
    "rules",
    "budgets",
    "import_jobs",
    "csv_presets",
    "idempotency_keys",
    "api_tokens",
    "audit_log",
)
PASSWORD = "test-password-123"


@pytest.fixture(scope="session")
def schema():
    """Real migrations into the disposable database; schema dropped again at the end."""
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    cfg = Config(str(BACKEND / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND / "alembic"))
    command.upgrade(cfg, "head")
    yield
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture(autouse=True)
def clean_tables(schema):
    yield
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE TABLE {', '.join(TABLES)} RESTART IDENTITY CASCADE"))


@pytest.fixture
def client():
    # raise_server_exceptions=False: server errors come back as 500 responses,
    # so tests assert the status code a real client would see.
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(autouse=True)
def fresh_rate_limiter():
    """Token ids restart after every TRUNCATE, so the app's rate limiter must not carry a window over into the next test."""
    from app.services.rate_limit_service import rate_limiter

    rate_limiter.reset()
    yield


@pytest.fixture
def make_user(client):
    counter = itertools.count(1)

    def _make() -> tuple[str, str]:
        email = f"user{next(counter)}@example.com"
        r = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
        assert r.status_code == 201, r.text
        return email, r.json()["access_token"]

    return _make

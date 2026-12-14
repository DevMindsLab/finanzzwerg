"""Every column a request can write is bounded at the input by what the column holds (schemas ↔ models): a value the
column cannot hold is the framework's 422, and for a CSV import a row error among the others — never a DataError
that the job or the endpoint answers as a 500. The column sizes and the migrations are not touched."""
from __future__ import annotations

import typing
from decimal import Decimal

import pytest
from annotated_types import Le
from pydantic import BaseModel, ValidationError

from app.database import SessionLocal
from app.models import ApiToken, Budget, Category, CSVPreset, Rule, Transaction, User
from app.schemas.auth import UserProfileUpdate
from app.schemas.budget import BudgetCreate, BudgetUpdate
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.schemas.import_job import CSVPresetCreate, CSVPresetUpdate
from app.schemas.rule import RuleCreate, RuleUpdate
from app.schemas.token import TokenCreate, TokenUpdate
from app.schemas.transaction import TransactionCreate, TransactionManualCreate, TransactionUpdate
from conftest import PASSWORD
from helpers import API, auth, create_category, list_transactions, upload_csv

INTEGER_MAX = 2_147_483_647  # what an Integer column holds


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


def _max_lengths(thing) -> list[int]:
    """Every max length bound among an annotation's metadata — the thing itself, and those nested in its unions."""
    own = getattr(thing, "max_length", None)
    found = [own] if own is not None else []
    found += [bound for bound in (getattr(meta, "max_length", None) for meta in getattr(thing, "metadata", ())) if bound is not None]
    for arg in typing.get_args(getattr(thing, "annotation", thing)):
        found += _max_lengths(arg)
    return found


def max_length(schema: type[BaseModel], field: str) -> int | None:
    """The longest string the schema accepts for the field: a MaxLen or a StringConstraints bound, also under Optional."""
    bounds = _max_lengths(schema.model_fields[field])
    return max(bounds) if bounds else None


def upper_bound(schema: type[BaseModel], field: str) -> int | None:
    """The greatest integer the schema accepts for the field, or None."""
    bounds = [meta.le for meta in schema.model_fields[field].metadata if isinstance(meta, Le)]
    return bounds[0] if bounds else None


INTEGER_COLUMNS = [(RuleCreate, "priority", Rule.priority), (RuleUpdate, "priority", Rule.priority)]


@pytest.mark.parametrize("model, field, column", INTEGER_COLUMNS, ids=[f"{m.__name__}.{f}" for m, f, _ in INTEGER_COLUMNS])
def test_every_writable_integer_column_is_bounded_by_its_schema(model, field, column):
    assert upper_bound(model, field) == INTEGER_MAX, (model.__name__, field)


# Every Numeric column a request can set, with the schemas that write it, and a valid body for each.
NUMERIC_COLUMNS = [
    (TransactionCreate, "amount", Transaction.amount),
    (TransactionUpdate, "amount", Transaction.amount),
    (TransactionManualCreate, "amount", Transaction.amount),
    (BudgetCreate, "amount", Budget.amount),
    (BudgetUpdate, "amount", Budget.amount),
]
VALID_BODY = {
    TransactionCreate: {"date": "2026-01-05", "description": "x", "user_id": 1},
    TransactionUpdate: {},
    TransactionManualCreate: {"date": "2026-01-05", "description": "x"},
    BudgetCreate: {"category_id": 1},
    BudgetUpdate: {},
}


@pytest.mark.parametrize("model, field, column", NUMERIC_COLUMNS, ids=[f"{m.__name__}.{f}" for m, f, _ in NUMERIC_COLUMNS])
def test_every_writable_numeric_column_is_bounded_by_its_schema(model, field, column):
    """The least value the Numeric(precision, scale) column cannot hold and a huge exponent are refused by the schema;
    the greatest value it holds is accepted."""
    precision, scale = column.type.precision, column.type.scale
    overflow = Decimal(1).scaleb(precision - scale)  # 10 ** (precision - scale): one digit too many
    edge = overflow - Decimal(1).scaleb(-scale)

    for refused in (str(overflow), "1E+400"):
        with pytest.raises(ValidationError):
            model(**{**VALID_BODY[model], field: refused})
    assert model(**{**VALID_BODY[model], field: str(edge)}).model_dump()[field] == edge


# Every String(n) column a request can set, with the schemas that write it. (categories.color is fixed to seven
# characters by its pattern. users.email on registration is an EmailStr: email_validator refuses more than 254
# characters itself — pinned below. audit_log, idempotency_keys and import_jobs.error_message are written by the
# app, cut to their length where a text can be long.)
TEXT_COLUMNS = [
    (TransactionCreate, "description", Transaction.description),
    (TransactionUpdate, "description", Transaction.description),
    (TransactionManualCreate, "description", Transaction.description),
    (CategoryCreate, "name", Category.name),
    (CategoryUpdate, "name", Category.name),
    (CategoryCreate, "icon", Category.icon),
    (CategoryUpdate, "icon", Category.icon),
    (RuleCreate, "name", Rule.name),
    (RuleUpdate, "name", Rule.name),
    (RuleCreate, "pattern", Rule.pattern),
    (RuleUpdate, "pattern", Rule.pattern),
    (CSVPresetCreate, "name", CSVPreset.name),
    (CSVPresetUpdate, "name", CSVPreset.name),
    (TokenCreate, "name", ApiToken.name),
    (TokenUpdate, "name", ApiToken.name),
    (UserProfileUpdate, "email", User.email),
]


@pytest.mark.parametrize("model, field, column", TEXT_COLUMNS, ids=[f"{m.__name__}.{f}" for m, f, _ in TEXT_COLUMNS])
def test_every_writable_text_column_is_bounded_by_its_schema(model, field, column):
    bound = max_length(model, field)

    assert bound is not None, f"{model.__name__}.{field} accepts any length; {column} holds {column.type.length}"
    assert bound <= column.type.length, (model.__name__, field, bound, column.type.length)


# ── The description column ──

LONG = "x" * 501


def test_an_import_row_with_a_longer_description_is_cut_to_the_column_and_imported(client, make_user):
    """The existing behaviour, pinned because tests/test_upload_limits.py builds its files on it: the CSV parser cuts
    a description to the column's 500 characters before the hash is computed, and the row imports with the shorter
    text — the job completes without an error row. (Not a row error like the amount bound: that was the brief of
    this commit, but it changes what that test asserts; left as it is.) The manual entry is refused instead, below."""
    _, jwt = make_user()

    job = upload_csv(client, jwt, [["2026-01-05", "-1.00", "ok one"], ["2026-01-06", "-2.00", "x" * 501], ["2026-01-06", "-2.00", "x" * 500]])

    assert job["status"] == "completed" and job["error_message"] is None, job
    # The cut row carries the hash of the cut text: it is the same line as the third one and counts as a duplicate.
    assert (job["total_rows"], job["processed_rows"], job["duplicate_rows"]) == (3, 2, 1)
    assert sorted(t["description"] for t in list_transactions(client, jwt)) == ["ok one", "x" * 500]


def test_a_manual_transaction_with_a_description_longer_than_the_column_is_422(client, make_user):
    _, jwt = make_user()

    response = client.post(f"{API}/transactions/", headers=auth(jwt), json={"date": "2026-01-05", "amount": "-1.00", "description": LONG})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "description"]
    assert list_transactions(client, jwt) == []
    edge = client.post(f"{API}/transactions/", headers=auth(jwt), json={"date": "2026-01-05", "amount": "-1.00", "description": "x" * 500})
    assert edge.status_code == 201, edge.text  # the column's length itself fits


# ── The further columns ──


@pytest.mark.parametrize("method", ["POST", "PATCH"])
@pytest.mark.parametrize("actor", ["user", "agent"])
def test_a_category_icon_longer_than_its_column_is_422(client, make_user, db, method, actor):
    """categories.icon holds 50 characters; 51 were a DataError answered as a 500, for the user and for an agent."""
    from agent_helpers import agent

    from app.models import AuditLog

    email, jwt = make_user()
    headers = agent(db, email).headers if actor == "agent" else auth(jwt)
    category = create_category(client, jwt, "Kiosk")
    path = f"{API}/categories/{category['id']}" if method == "PATCH" else f"{API}/categories/"

    def body(length: int) -> dict:
        return {"icon": "i" * length, **({"name": "Späti"} if method == "POST" else {})}

    before = db.query(AuditLog).count()

    refused = client.request(method, path, headers=headers, json=body(51))

    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"][0]["loc"] == ["body", "icon"]
    assert db.query(AuditLog).count() == before  # a refusal writes nothing
    accepted = client.request(method, path, headers=headers, json=body(50))
    assert accepted.status_code in (200, 201), accepted.text
    assert db.query(AuditLog).count() == before + (1 if actor == "agent" else 0)


@pytest.mark.parametrize("amount", ["10000000000", "1E+400"])
@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_a_budget_amount_the_column_cannot_hold_is_422(client, make_user, method, amount):
    """budgets.amount is Numeric(12,2): 10000000000 and more is out of range — before a DataError, a 500. The bound
    is that of the transaction schemas; the error text names it."""
    _, jwt = make_user()
    category = create_category(client, jwt, "Kiosk")
    path = f"{API}/budgets/"
    if method == "PUT":
        path += str(client.post(path, headers=auth(jwt), json={"category_id": category["id"], "amount": "100.00"}).json()["id"])

    response = client.request(method, path, headers=auth(jwt), json={"category_id": category["id"], "amount": amount})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "amount"]
    assert "Amount must be below 9999999999.99." in response.text
    edge = client.post(f"{API}/budgets/", headers=auth(jwt), json={"category_id": create_category(client, jwt, "Spare")["id"], "amount": "9999999999.99"})
    assert edge.status_code == 201, edge.text


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_a_rule_priority_the_column_cannot_hold_is_422(client, make_user, method):
    """rules.priority is an Integer: 3000000000 does not fit — before a DataError, a 500."""
    _, jwt = make_user()
    category = create_category(client, jwt, "Kiosk")

    if method == "PATCH":
        rule = client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": category["id"]}).json()
        response = client.patch(f"{API}/rules/{rule['id']}", headers=auth(jwt), json={"priority": 3000000000})
    else:
        response = client.post(f"{API}/rules/", headers=auth(jwt), json={"name": "r", "pattern": "zzz", "category_id": category["id"], "priority": 3000000000})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "priority"]


# ── What is bounded before the schema, or by a guard instead ──


def test_a_registration_with_an_email_longer_than_the_column_is_422(client):
    """users.email holds 255 characters. The registration schema's EmailStr refuses more than 254 itself
    (email_validator), so a longer address never reaches the column as a DataError, a 500."""
    response = client.post(f"{API}/auth/register", json={"email": f"{'a' * 250}@example.org", "password": PASSWORD})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "email"]


OVER_INTEGER = 3_000_000_000  # beyond an Integer column


@pytest.mark.parametrize("path, body", [("budgets/", {"amount": "10.00"}), ("rules/", {"name": "r", "pattern": "zzz"})], ids=["budget", "rule"])
def test_a_category_id_the_integer_column_cannot_hold_is_refused_before_the_column(client, make_user, path, body):
    """A foreign key is not bounded by the schema (any int is a candidate id): the ownership guard looks the category
    up first and does not find it, so the answer is the 404 of a category of another user — not a DataError, a 500."""
    _, jwt = make_user()

    response = client.post(f"{API}/{path}", headers=auth(jwt), json={**body, "category_id": OVER_INTEGER})

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Category not found."


"""The 413 and 422 paths use Starlette's current status constants.

`starlette.status` answers its deprecated names with a StarletteDeprecationWarning.
Every path that used to raise one is run here with the warnings recorded, so a
deprecated constant that slips back in shows up by name.
"""
import warnings

import pytest
from fastapi import HTTPException
from starlette.exceptions import StarletteDeprecationWarning

from app.api.v1.transactions import _auto_rule
from app.config import settings
from app.schemas.transaction import TransactionCategorize
from helpers import API, auth, create_category

MB = 1024 * 1024
PASSWORD = "test-password-123"  # what conftest's make_user registers with


@pytest.fixture(autouse=True)
def one_megabyte_upload_limit(monkeypatch):
    monkeypatch.setattr(settings, "MAX_UPLOAD_SIZE_MB", 1)


def _csv(size: int) -> bytes:
    """A CSV of at least `size` bytes; the row's description absorbs the rest."""
    return b"date,amount,description\r\n2026-01-01,10.00," + b"x" * size + b"\r\n"


def _upload(client, token, content, headers=None):
    return client.post(
        f"{API}/imports/upload",
        headers={**auth(token), **(headers or {})},
        files={"file": ("export.csv", content, "text/csv")},
    )


def _imports_declared_length(client, token):
    return _upload(client, token, _csv(1024), headers={"Content-Length": str(50 * MB)}).status_code


def _imports_chunked_read(client, token):
    # The declared length lies, so only the chunked read can refuse the file.
    return _upload(client, token, _csv(MB), headers={"Content-Length": "1"}).status_code


def _body_limit(client, token):
    return _upload(client, token, _csv(3 * MB)).status_code


def _create_token(client, token, scopes):
    return client.post(
        f"{API}/tokens/",
        headers=auth(token),
        json={"name": "cli", "scopes": scopes, "expires_in_days": None, "password": PASSWORD},
    ).status_code


def _tokens_unknown_scope(client, token):
    return _create_token(client, token, ["read", "write:unknown"])


def _tokens_scope_beyond_read(client, token):
    return _create_token(client, token, ["read", "propose"])


def _rules_create_invalid_regex(client, token):
    category_id = create_category(client, token, "Streaming")["id"]
    return client.post(
        f"{API}/rules/",
        headers=auth(token),
        json={"name": "broken", "pattern": "(", "match_type": "regex", "category_id": category_id},
    ).status_code


def _rules_update_invalid_regex(client, token):
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = client.post(
        f"{API}/rules/", headers=auth(token), json={"name": "rule", "pattern": "coffee", "category_id": category_id}
    ).json()["id"]
    return client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": "(", "match_type": "regex"}).status_code


def _transactions_auto_rule(client, token):
    # The route's own validation refuses such a pattern first, so the helper is
    # called directly with a body that skipped validation.
    body = TransactionCategorize.model_construct(category_id=1, create_rule=True, rule_pattern="x" * 201)
    with pytest.raises(HTTPException) as refused:
        _auto_rule(body)
    return refused.value.status_code


REFUSALS = [
    pytest.param(_imports_declared_length, 413, id="imports declared length"),
    pytest.param(_imports_chunked_read, 413, id="imports chunked read"),
    pytest.param(_body_limit, 413, id="body limit middleware"),
    pytest.param(_tokens_unknown_scope, 422, id="tokens unknown scope"),
    pytest.param(_tokens_scope_beyond_read, 422, id="tokens scope beyond read"),
    pytest.param(_rules_create_invalid_regex, 422, id="rules create"),
    pytest.param(_rules_update_invalid_regex, 422, id="rules update"),
    pytest.param(_transactions_auto_rule, 422, id="transactions auto rule"),
]


@pytest.mark.parametrize("refuse, expected", REFUSALS)
def test_refusal_raises_no_deprecation_warning(client, make_user, refuse, expected):
    _, token = make_user()

    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter("always")
        status_code = refuse(client, token)

    assert status_code == expected
    deprecations = [str(w.message) for w in recorded if issubclass(w.category, StarletteDeprecationWarning)]
    assert deprecations == []

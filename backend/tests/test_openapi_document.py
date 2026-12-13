"""The OpenAPI document describes every operation: what it does, how to name it, what it returns."""
import re

from app.main import app

HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
# <resource>_<action> in snake case, what client generators turn into method names.
OPERATION_ID = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


def _operations() -> dict[tuple[str, str], dict]:
    """(METHOD, path) → operation, for every operation the document lists."""
    return {
        (method.upper(), path): operation
        for path, item in app.openapi()["paths"].items()
        for method, operation in item.items()
        if method in HTTP_METHODS
    }


def test_every_operation_has_a_summary_and_a_resource_action_operation_id():
    undocumented = [
        f"{method} {path}: summary={operation.get('summary')!r}, operationId={operation.get('operationId')!r}"
        for (method, path), operation in _operations().items()
        if not operation.get("summary") or not OPERATION_ID.fullmatch(operation.get("operationId") or "")
    ]

    assert undocumented == []


def test_operation_ids_are_unique():
    ids = [operation.get("operationId") for operation in _operations().values()]

    assert len(ids) == len(set(ids))


def test_every_2xx_response_declares_what_it_returns():
    """Every 2xx answer other than 204 carries a JSON schema, and an object schema names its keys."""
    undescribed = []
    for (method, path), operation in _operations().items():
        for code, response in operation["responses"].items():
            if not code.startswith("2") or code == "204":
                continue
            schema = (response.get("content") or {}).get("application/json", {}).get("schema")
            if not schema:
                undescribed.append(f"{method} {path} {code}: no application/json schema")
            elif schema.get("type") == "object" and not schema.get("properties"):
                undescribed.append(f"{method} {path} {code}: object schema without properties")

    assert undescribed == []


def test_export_declares_csv_besides_json():
    operation = _operations()[("GET", "/api/v1/transactions/export")]

    assert sorted(operation["responses"]["200"]["content"]) == ["application/json", "text/csv"]

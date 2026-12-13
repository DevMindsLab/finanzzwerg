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


def _resource(path: str) -> str:
    """The collection an operation belongs to: its first segment under /api/v1 (health stands alone)."""
    parts = path.split("/")
    return parts[3] if len(parts) > 3 else "health"


def test_every_operation_has_a_summary_and_a_resource_action_operation_id():
    # FastAPI fills a summary and an operation id from the function name when a
    # route declares none, which looks like `login_api_v1_auth_login_post`: it
    # embeds the path and repeats the resource instead of naming an action.
    undocumented = []
    for (method, path), operation in _operations().items():
        operation_id = operation.get("operationId") or ""
        resource = _resource(path)
        right_form = (
            operation_id.startswith(resource + "_")
            and not operation_id.startswith(f"{resource}_{resource}_")
            and "api_v1" not in operation_id
            and OPERATION_ID.fullmatch(operation_id)
        )
        if not operation.get("summary") or not right_form:
            undocumented.append(f"{method} {path}: summary={operation.get('summary')!r}, operationId={operation_id!r}")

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

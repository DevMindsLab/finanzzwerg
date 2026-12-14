"""The agent documentation stays true to the API: paths, error texts, scopes, enums (Task 1.11); the operations and
error codes M2 added, both ways (M2 integration)."""
from __future__ import annotations

import importlib
import json
import re
from pathlib import Path

from fastapi import status

from app.main import app
from app.models.import_job import ImportJobStatus
from app.models.rule import MatchType
from app.models.transaction import TransactionStatus
from app.services.token_service import ALL_SCOPES

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "agent-api.md"
LLMS = ROOT / "llms.txt"
APP_DIR = ROOT / "backend" / "app"

# A path as the documentation writes it: /api plus segments, which may carry a
# placeholder ({txn_id}, <id>), a wildcard (*), a file name (.json) or a
# concrete id from an example. A trailing slash, when written, is kept.
# Source paths such as backend/app/api/deps.py are not routes.
PATH_TOKEN = re.compile(r"(?<!app)/api(?:/[A-Za-z0-9_.*\-\[\]{}<>]+)*/?")
SCOPE_TOKEN = re.compile(r"`(read|propose|write:[a-z]+)`")
EXPORT_CAP_DOCUMENTED = re.compile(r"Export exceeds the limit of \d+ rows\. Narrow the filter\.")
EXPORT_CAP_TEMPLATE = "Export exceeds the limit of {row_limit} rows. Narrow the filter."
PROPOSE_REFUSAL = "The propose scope is not available before milestone M3."
READ_ONLY_REFUSAL = "Only the read scope is available so far."

# ── What M2 added ────────────────────────────────────────────────────────────
# An operation as the guide writes it: the method, a space, the path.
OPERATION_IN_TEXT = re.compile(r"\b(GET|HEAD|POST|PUT|PATCH|DELETE) (/api(?:/[A-Za-z0-9_.*\-\[\]{}<>]+)*/?)")
HTTP_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}
# The operations M2 added, as the OpenAPI document spells them.
M2_OPERATIONS = {
    ("PATCH", "/api/v1/tokens/{token_id}"),
    ("POST", "/api/v1/tokens/{token_id}/pause"),
    ("POST", "/api/v1/tokens/{token_id}/resume"),
    ("POST", "/api/v1/audit/{entry_id}/undo"),
    ("POST", "/api/v1/audit/undo-since"),
}
# A row of the guide's code table: | `code` | status | … . Read from the Errors section alone, where every
# such row is a code (the token limits table names keys with 3-digit defaults in the same shape).
ERRORS_SECTION = re.compile(r"^## \d+\. Errors\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
CODE_ROW = re.compile(r"^\| `([a-z_]+)` \| (\d{3}) \|", re.MULTILINE)
# The error codes of M2, with the 500 that was the only one before.
M2_CODES = {
    "rate_limited",
    "limit_exceeded",
    "invalid_idempotency_key",
    "idempotency_conflict",
    "idempotency_in_progress",
    "not_found",
    "not_undoable",
    "already_undone",
    "undo_conflict",
    "internal_error",
}
# Every ApiError the app raises: the status expression, then the code as a literal or a module constant.
API_ERROR_CALL = re.compile(r'ApiError\(\s*([^,]+?)\s*,\s*("[a-z_]+"|[A-Za-z_][A-Za-z_0-9]*)\s*,')
# Error texts of M2 that stand still, in the guide and in the source alike.
M2_ERROR_TEXTS = (
    "Token is paused.",
    "Rate limit exceeded.",
    "Idempotency-Key must be 1 to 128 printable ASCII characters (33 to 126).",
    "Idempotency-Key was already used for another request.",
    "A request with this Idempotency-Key is still in progress.",
    "Idempotent-Replayed",
    "Entry not found.",
    "This entry cannot be undone.",
    "This entry was already undone.",
)
# The reasons an undo conflict names (undo_service), each in the guide and in the module.
UNDO_REASONS = (
    "the row changed since",
    "the row is gone",
    "a row with that id exists",
    "a category of that name exists",
    "a budget for that category exists",
    "a preset of that name exists",
    "a transaction with that hash exists",
    "its category is gone",
    "its import job is gone",
    "a transaction, rule or budget references it",
    "its recorded state is missing",
)


def _normalize(path: str) -> str:
    """A path regardless of parameter naming, concrete ids and trailing slash."""
    path = re.sub(r"\{[^}]*\}|<[^>]*>", "{}", path)
    path = re.sub(r"/\d+(?=/|$)", "/{}", path)
    return path.rstrip("/")


def _documented_paths(*files: Path) -> list[str]:
    return sorted({match for file in files for match in PATH_TOKEN.findall(file.read_text(encoding="utf-8"))})


def _app_source() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(APP_DIR.rglob("*.py")))


def test_every_documented_api_path_exists_in_the_openapi_document():
    schema = set(app.openapi()["paths"])
    exact = {_normalize(path) for path in schema}
    public = {app.openapi_url, app.docs_url, app.redoc_url}
    missing = []
    for path in _documented_paths(GUIDE, LLMS):
        if path.rstrip("/") == "/api/v1" or path in public:  # the base path, the public documents
            continue
        if path.endswith("/*"):
            if not any(route.startswith(path[:-1]) for route in schema):
                missing.append(path)
        elif _normalize(path) and _normalize(path) not in exact:
            missing.append(path)

    assert missing == [], f"Documented, but not a route: {missing}"


def test_collection_paths_are_documented_with_their_trailing_slash():
    """A collection written without its slash would 307; the guide must show the real form."""
    documented = set(_documented_paths(GUIDE, LLMS))
    wrong = []
    for route in app.openapi()["paths"]:
        if route.endswith("/"):
            if route not in documented:
                wrong.append(f"{route} (missing or written without the slash)")
            if route[:-1] in documented:
                wrong.append(f"{route[:-1]} (collection without the slash)")
    assert wrong == [], f"Collection paths in the wrong form: {wrong}"


def test_documented_error_texts_match_the_source():
    from app.api.v1.tokens import AVAILABLE_SCOPES
    from app.api.v1.transactions import EXPORT_ROW_LIMIT, _export_too_large_detail

    guide = GUIDE.read_text(encoding="utf-8")
    source = _app_source()

    assert AVAILABLE_SCOPES == ["read", "write:transactions", "write:rules", "write:categories", "write:budgets", "write:imports"]
    assert PROPOSE_REFUSAL in guide
    assert PROPOSE_REFUSAL in source
    # The M1 refusal went with the scopes it described: neither the guide nor the source may carry it on.
    assert READ_ONLY_REFUSAL not in guide
    assert READ_ONLY_REFUSAL not in source

    export_cap = _export_too_large_detail(EXPORT_ROW_LIMIT)
    assert export_cap == f"Export exceeds the limit of {EXPORT_ROW_LIMIT} rows. Narrow the filter."
    assert set(EXPORT_CAP_DOCUMENTED.findall(guide)) == {export_cap}
    assert EXPORT_CAP_TEMPLATE in source
    example = app.openapi()["paths"]["/api/v1/transactions/export"]["get"]["responses"]["413"]
    assert example["content"]["application/json"]["example"]["detail"] == export_cap


def _get_200_schema(route: str):
    """The JSON schema of the GET 200 response, with a $ref resolved."""
    spec = app.openapi()
    content = spec["paths"][route]["get"]["responses"]["200"]["content"]
    schema = content.get("application/json", {}).get("schema", {})
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = spec["components"]["schemas"][name]
    return schema


def test_documented_listing_and_update_claims_match_the_route_table():
    """Claims an integration depends on: which listings are paged, which verb updates what."""
    paths = app.openapi()["paths"]
    paged = sorted(
        route for route, ops in paths.items()
        if "get" in ops and "properties" in _get_200_schema(route) and "items" in _get_200_schema(route)["properties"]
    )
    assert paged == ["/api/v1/transactions/", "/api/v1/transactions/inbox"], paged

    verbs = {(route, method) for route, ops in paths.items() for method in ops}
    assert ("/api/v1/budgets/{budget_id}", "put") in verbs and ("/api/v1/budgets/{budget_id}", "patch") not in verbs
    assert ("/api/v1/presets/{preset_id}", "put") in verbs and ("/api/v1/presets/{preset_id}", "patch") not in verbs

    guide = GUIDE.read_text(encoding="utf-8")
    assert "bare JSON array without paging" in guide
    assert "updated with `PUT`, not `PATCH`" in guide


def test_llms_txt_points_at_the_guide():
    assert GUIDE.is_file()
    assert "docs/agent-api.md" in LLMS.read_text(encoding="utf-8")


AUDIT_SECTION = re.compile(r"^## \d+\. Audit log\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)


def test_the_guide_declares_what_the_audit_listing_does_with_raw_data():
    """`GET /api/v1/audit/` leaves `raw_data` out of before and after unless `include_raw=true` is asked for — said
    in the guide's audit section alone (the transactions listing has had its own sentence since M1), and a boolean
    query parameter of that route in the OpenAPI document."""
    section = AUDIT_SECTION.search(GUIDE.read_text(encoding="utf-8"))
    assert section is not None, "the guide has no Audit log section"
    assert "`include_raw=true`" in section.group(1) and "left out of the listing" in section.group(1)
    assert "the stored rows keep it" in section.group(1)  # the undo routes restore from the rows, not the listing

    parameters = app.openapi()["paths"]["/api/v1/audit/"]["get"]["parameters"]
    include_raw = [parameter for parameter in parameters if parameter["name"] == "include_raw"]
    assert len(include_raw) == 1, [parameter["name"] for parameter in parameters]
    assert include_raw[0]["in"] == "query" and include_raw[0]["schema"]["type"] == "boolean"
    assert include_raw[0]["schema"]["default"] is False


def test_llms_txt_states_what_an_agent_can_do_since_m2():
    """The M1 sentence is gone; what an agent can do now is said, in the words the guide uses for it."""
    llms = LLMS.read_text(encoding="utf-8")

    assert "can only read" not in llms
    assert "M1" not in llms
    for word in ("M2", "`write:*`", "limits", "rate limit", "audited", "undone", "Idempotency-Key", "M3"):
        assert word in llms, word


# ── What M2 added: operations and error codes, both ways ─────────────────────


def _served_operations() -> set[tuple[str, str]]:
    """(METHOD, normalized path) for every operation the OpenAPI document describes."""
    return {
        (method.upper(), _normalize(route))
        for route, ops in app.openapi()["paths"].items()
        for method in ops
        if method in HTTP_METHODS
    }


def _documented_operations(*files: Path) -> set[tuple[str, str]]:
    """(METHOD, normalized path) for every operation the documentation writes with its method."""
    return {
        (method, _normalize(path))
        for file in files
        for method, path in OPERATION_IN_TEXT.findall(file.read_text(encoding="utf-8"))
    }


def _normalized_operations(operations: set[tuple[str, str]]) -> set[tuple[str, str]]:
    return {(method, _normalize(path)) for method, path in operations}


def test_the_guide_names_the_operations_m2_added():
    """Both ways: every operation M2 added is in the guide with its method, and every operation the guide
    writes with a method is one the API serves — so a path or a verb cannot drift into the guide unnoticed."""
    served = _served_operations()
    documented = _documented_operations(GUIDE, LLMS)
    expected = _normalized_operations(M2_OPERATIONS)

    assert expected <= served  # the list itself is the API's
    assert sorted(expected - documented) == []
    assert sorted(documented - served) == []
    # The verbs are the API's, not the neighbouring ones: the token is changed with PATCH (and revoked with
    # DELETE, never PUT); pause, resume and both undo routes take POST.
    verbs = {route: {method for method in ops if method in HTTP_METHODS} for route, ops in app.openapi()["paths"].items()}
    assert verbs["/api/v1/tokens/{token_id}"] == {"patch", "delete"}
    assert verbs["/api/v1/audit/undo-since"] == {"post"} and verbs["/api/v1/audit/{entry_id}/undo"] == {"post"}
    assert verbs["/api/v1/tokens/{token_id}/pause"] == verbs["/api/v1/tokens/{token_id}/resume"] == {"post"}


def _raised_codes() -> dict[str, int]:
    """code -> status, from every ApiError the app raises and from the 500 of the error middleware.

    The status is a literal or a `status.HTTP_*` attribute; the code a literal or a module constant
    of the file that raises it.
    """
    codes = {"internal_error": 500}
    assert '"code": "internal_error"' in (APP_DIR / "api" / "errors.py").read_text(encoding="utf-8")
    for path in sorted(APP_DIR.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        module = importlib.import_module(".".join(path.relative_to(ROOT / "backend").with_suffix("").parts))
        for status_expr, code_expr in API_ERROR_CALL.findall(path.read_text(encoding="utf-8")):
            status_code = int(status_expr) if status_expr.isdigit() else getattr(status, status_expr.rsplit(".", 1)[-1])
            code = json.loads(code_expr) if code_expr.startswith('"') else getattr(module, code_expr)
            assert codes.setdefault(code, status_code) == status_code, f"{code} is raised with two statuses"
    return codes


def test_the_guide_tables_every_error_code_with_the_status_it_is_raised_with():
    """Both ways: the code table of the guide names exactly the codes the app raises, each with the status
    it is raised with — none missing, none invented. The codes of M2 are named here, so a code that
    leaves the app must be struck from this list and from the guide together."""
    raised = _raised_codes()
    guide = GUIDE.read_text(encoding="utf-8")
    section = ERRORS_SECTION.search(guide)
    assert section is not None, "the guide has no Errors section"
    documented = {code: int(status_code) for code, status_code in CODE_ROW.findall(section.group(1))}

    assert set(raised) == M2_CODES
    assert documented == raised
    # The shape the table's codes travel in, next to the detail and the request id.
    assert '{"detail": "<text>", "code": "<code>", "request_id": "…"}' in guide
    assert '{"detail": "Limit \'max_bulk\'.", "code": "limit_exceeded", "request_id": "…"}' in guide


def test_the_m2_error_texts_match_the_source():
    """Every text M2 answers with stands in the guide as it stands in the source; the two that are built
    at runtime stand in the guide with their shape and in the source with its template."""
    guide = GUIDE.read_text(encoding="utf-8")
    source = _app_source()

    for text in M2_ERROR_TEXTS:
        assert text in guide, text
        assert text in source, text
    for reason in UNDO_REASONS:
        assert reason in guide, reason
        assert reason in source, reason
    assert "Limit '{key}'." in source and "Limit 'max_bulk'." in guide
    assert "Limit 'budget_max_change_pct'. Limit 'budget_max_change_abs'." in guide
    assert "cannot be undone: {reason}." in source and "Entry <id> cannot be undone: <reason>." in guide


def test_the_guide_lists_the_known_scopes_and_enum_values():
    guide = GUIDE.read_text(encoding="utf-8")

    assert set(SCOPE_TOKEN.findall(guide)) == set(ALL_SCOPES)
    for enum in (TransactionStatus, MatchType, ImportJobStatus):
        documented = set(re.findall(r"`([a-z_]+)`", guide))
        assert {member.value for member in enum} <= documented, enum.__name__

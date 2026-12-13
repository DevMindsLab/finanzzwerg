"""The agent documentation stays true to the API: paths, error texts, scopes, enums (Task 1.11)."""
from __future__ import annotations

import re
from pathlib import Path

from app.main import app
from app.models.import_job import ImportJobStatus
from app.models.rule import MatchType
from app.models.transaction import TransactionStatus
from app.services.token_service import ALL_SCOPES

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs" / "agent-api.md"
LLMS = ROOT / "llms.txt"
APP_DIR = ROOT / "backend" / "app"

# A path as the documentation writes it: /api/v1 plus segments, which may carry
# a placeholder ({txn_id}, <id>), a wildcard (*) or a concrete id from an example.
PATH_TOKEN = re.compile(r"/api/v1(?:/[A-Za-z0-9_\-*\[\]{}<>]+)*")
SCOPE_TOKEN = re.compile(r"`(read|propose|write:[a-z]+)`")
EXPORT_CAP_DOCUMENTED = re.compile(r"Export exceeds the limit of \d+ rows\. Narrow the filter\.")
EXPORT_CAP_TEMPLATE = "Export exceeds the limit of {row_limit} rows. Narrow the filter."
SCOPE_REFUSAL = "Only the read scope is available so far."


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
    missing = []
    for path in _documented_paths(GUIDE, LLMS):
        if path.rstrip("/") == "/api/v1":  # the base path itself
            continue
        if path.endswith("/*"):
            if not any(route.startswith(path[:-1]) for route in schema):
                missing.append(path)
        elif _normalize(path) and _normalize(path) not in exact:
            missing.append(path)

    assert missing == [], f"Documented, but not a route: {missing}"


def test_documented_error_texts_match_the_source():
    from app.api.v1.tokens import AVAILABLE_SCOPES
    from app.api.v1.transactions import EXPORT_ROW_LIMIT, _export_too_large_detail

    guide = GUIDE.read_text(encoding="utf-8")
    source = _app_source()

    assert AVAILABLE_SCOPES == ["read"]
    assert SCOPE_REFUSAL in guide
    assert SCOPE_REFUSAL in source

    export_cap = _export_too_large_detail(EXPORT_ROW_LIMIT)
    assert export_cap == f"Export exceeds the limit of {EXPORT_ROW_LIMIT} rows. Narrow the filter."
    assert set(EXPORT_CAP_DOCUMENTED.findall(guide)) == {export_cap}
    assert EXPORT_CAP_TEMPLATE in source
    example = app.openapi()["paths"]["/api/v1/transactions/export"]["get"]["responses"]["413"]
    assert example["content"]["application/json"]["example"]["detail"] == export_cap


def test_llms_txt_points_at_the_guide():
    assert GUIDE.is_file()
    assert "docs/agent-api.md" in LLMS.read_text(encoding="utf-8")


def test_the_guide_lists_exactly_the_known_scopes_and_enum_values():
    guide = GUIDE.read_text(encoding="utf-8")

    assert set(SCOPE_TOKEN.findall(guide)) == set(ALL_SCOPES)
    for enum in (TransactionStatus, MatchType, ImportJobStatus):
        documented = set(re.findall(r"`([a-z_]+)`", guide))
        assert {member.value for member in enum} <= documented, enum.__name__

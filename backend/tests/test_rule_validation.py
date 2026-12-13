"""Input validation on rule writes."""
import threading

from app.api import errors as errors_module
from app.database import SessionLocal
from app.models.rule import MatchType, Rule
from app.models.user import User
from app.schemas import rule as rule_schema
from helpers import API, auth, create_category

# Nested bounded repeats whose compilation runs for minutes.
PATHOLOGICAL_COMPILE_PATTERN = r"(?:(?:(?:a{1000}){1000}){1000})"


def _insert_regex_rule(email: str, category_id: int, pattern: str) -> None:
    """A stored regex rule that predates the validation on write."""
    with SessionLocal() as db:
        user_id = db.query(User.id).filter(User.email == email).scalar()
        db.add(
            Rule(
                name="legacy", pattern=pattern, match_type=MatchType.REGEX,
                category_id=category_id, user_id=user_id, is_active=True, priority=0,
            )
        )
        db.commit()


def test_rule_update_rejects_null_category_with_422(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Own")["id"]
    rule_id = client.post(
        f"{API}/rules/", headers=auth(token), json={"name": "r", "pattern": "x", "category_id": category_id}
    ).json()["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"category_id": None})

    assert response.status_code == 422
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()["category_id"] == category_id


def test_rule_for_a_missing_category_is_404(client, make_user):
    _, token = make_user()

    response = client.post(f"{API}/rules/", headers=auth(token), json={"name": "r", "pattern": "x", "category_id": 999999})

    assert response.status_code == 404


def test_updating_only_is_active_skips_the_pattern_check(client, make_user):
    email, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    _insert_regex_rule(email, category_id, PATHOLOGICAL_COMPILE_PATTERN)
    rule_id = client.get(f"{API}/rules/", headers=auth(token)).json()[0]["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"is_active": False})

    assert response.status_code == 200, response.text
    assert response.json()["is_active"] is False


def test_rule_create_model_does_not_compile_the_pattern(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(rule_schema, "ensure_compilable", lambda pattern: calls.append(pattern))

    rule_schema.RuleCreate(name="r", pattern="(", match_type="regex", category_id=1)

    assert calls == []


def test_pattern_check_runs_off_the_event_loop(client, make_user, monkeypatch):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    loop_threads, guard_threads = [], []
    real_request_id_from = errors_module.request_id_from
    real_guard = rule_schema.ensure_compilable

    def note_request_id(request):
        loop_threads.append(threading.current_thread())
        return real_request_id_from(request)

    def note_guard(pattern):
        guard_threads.append(threading.current_thread())
        real_guard(pattern)

    monkeypatch.setattr(errors_module, "request_id_from", note_request_id)
    monkeypatch.setattr(rule_schema, "ensure_compilable", note_guard)

    response = client.post(
        f"{API}/rules/",
        headers=auth(token),
        json={"name": "r", "pattern": r"^coffee \d+$", "match_type": "regex", "category_id": category_id},
    )

    assert response.status_code == 201, response.text
    assert guard_threads and guard_threads[0] is not loop_threads[-1]

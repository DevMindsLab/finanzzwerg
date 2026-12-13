"""Rule engine hardening: pattern validation on write and bounded regex matching."""
import logging
import multiprocessing
import os
import threading
import time

import pytest

from app.database import SessionLocal
from app.models.rule import MatchType, Rule
from app.models.user import User
from app.services import regex_guard
from app.services import rule_service as service_module
from app.services.regex_guard import PatternTooComplex
import regex_guard_cpu_child
from helpers import API, auth, create_category, list_transactions, upload_csv


def _create_rule(client, token: str, category_id: int, **fields) -> dict:
    payload = {"name": "rule", "pattern": "coffee", "category_id": category_id, **fields}
    r = client.post(f"{API}/rules/", headers=auth(token), json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_pattern_longer_than_200_is_rejected(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = _create_rule(client, token, category_id, pattern="x" * 200)["id"]

    too_long = client.post(
        f"{API}/rules/", headers=auth(token),
        json={"name": "too long", "pattern": "x" * 201, "category_id": category_id},
    )
    too_long_update = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": "x" * 201})

    assert too_long.status_code == 422
    assert too_long_update.status_code == 422
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()["pattern"] == "x" * 200


def test_invalid_regex_is_rejected_with_422(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]

    response = client.post(
        f"{API}/rules/",
        headers=auth(token),
        json={"name": "broken", "pattern": "(", "match_type": "regex", "category_id": category_id},
    )

    assert response.status_code == 422
    assert "regular expression" in response.json()["detail"]
    assert client.get(f"{API}/rules/", headers=auth(token)).json() == []


def test_invalid_regex_on_update_is_rejected_and_rule_unchanged(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = _create_rule(client, token, category_id, pattern=r"^coffee \d+$", match_type="regex")["id"]

    response = client.patch(
        f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": "(", "match_type": "regex"}
    )

    assert response.status_code == 422
    assert "regular expression" in response.json()["detail"]
    stored = client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()
    assert (stored["pattern"], stored["match_type"]) == (r"^coffee \d+$", "regex")


def test_update_changing_only_match_type_to_regex_validates_stored_pattern(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = _create_rule(client, token, category_id, pattern="(")["id"]  # fine as a substring

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"match_type": "regex"})

    assert response.status_code == 422
    stored = client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()
    assert (stored["pattern"], stored["match_type"]) == ("(", "substring")


def test_update_changing_only_pattern_validates_against_stored_match_type(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = _create_rule(client, token, category_id, pattern=r"^coffee \d+$", match_type="regex")["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": "("})

    assert response.status_code == 422
    stored = client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()
    assert (stored["pattern"], stored["match_type"]) == (r"^coffee \d+$", "regex")


def test_valid_regex_still_categorizes(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "NETFLIX monthly"], ["2026-11-04", "-4.50", "Bakery"]])
    _create_rule(client, token, category_id, pattern=r"^netflix\b", match_type="regex")

    by_description = {t["description"]: t for t in list_transactions(client, token)}
    netflix = by_description["NETFLIX monthly"]
    assert (netflix["category_id"], netflix["status"]) == (category_id, "categorized")
    assert by_description["Bakery"]["status"] == "uncategorized"


def test_catastrophic_regex_times_out_instead_of_hanging(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "a" * 60]])
    _create_rule(client, token, category_id, pattern=r"(a+)+!$", match_type="regex")

    started = time.monotonic()
    response = client.post(f"{API}/rules/apply", headers=auth(token))
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert response.json() == {"categorized": 0}
    assert elapsed < 1.0
    assert list_transactions(client, token)[0]["status"] == "uncategorized"


# 34 characters: nested bounded repeats whose compilation runs for minutes.
PATHOLOGICAL_COMPILE_PATTERN = r"(?:(?:(?:a{1000}){1000}){1000})"
# Compiles in well under a second but needs a few hundred megabytes.
MEMORY_HEAVY_PATTERN = r"((a{100}){100}){100}"


def test_pathological_compile_pattern_is_rejected_quickly(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]

    started = time.monotonic()
    response = client.post(
        f"{API}/rules/",
        headers=auth(token),
        json={"name": "bomb", "pattern": PATHOLOGICAL_COMPILE_PATTERN, "match_type": "regex", "category_id": category_id},
    )
    elapsed = time.monotonic() - started

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Pattern is too complex to compile."
    assert elapsed < 6.0
    assert client.get(f"{API}/rules/", headers=auth(token)).json() == []


@pytest.mark.parametrize("pattern", [MEMORY_HEAVY_PATTERN, r"((a{70}){100}){100}"])
def test_memory_heavy_pattern_is_rejected(client, make_user, pattern):
    # The second pattern stays inside the child's address-space limit but peaks
    # at about 200 MB, so it exercises the memory budget itself.
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]

    response = client.post(
        f"{API}/rules/",
        headers=auth(token),
        json={"name": "bomb", "pattern": pattern, "match_type": "regex", "category_id": category_id},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Pattern is too complex to compile."
    assert client.get(f"{API}/rules/", headers=auth(token)).json() == []


def test_compile_check_accepts_ordinary_patterns(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]

    for pattern in (r"^\d{4}-\d{2}-\d{2}$", r"(?i)rewe|aldi|lidl"):
        response = client.post(
            f"{API}/rules/",
            headers=auth(token),
            json={"name": pattern, "pattern": pattern, "match_type": "regex", "category_id": category_id},
        )
        assert response.status_code == 201, response.text

    assert len(client.get(f"{API}/rules/", headers=auth(token)).json()) == 2


def test_compile_check_applies_on_update_too(client, make_user):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    rule_id = _create_rule(client, token, category_id, pattern=r"^coffee \d+$", match_type="regex")["id"]

    response = client.patch(f"{API}/rules/{rule_id}", headers=auth(token), json={"pattern": PATHOLOGICAL_COMPILE_PATTERN})

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Pattern is too complex to compile."
    assert client.get(f"{API}/rules/{rule_id}", headers=auth(token)).json()["pattern"] == r"^coffee \d+$"


@pytest.mark.parametrize("report", [("timeout",), ("died",), ("failure", "MemoryError")])
def test_compile_guard_refuses_pattern_when_child_fails(report):
    # Shapes the API tests cannot reach deterministically: a child that fails
    # must refuse the pattern instead of raising something else.
    with pytest.raises(PatternTooComplex):
        regex_guard._judge(report, "a")


def test_compile_guard_terminates_a_child_past_the_wall_clock_budget(monkeypatch):
    # The pathological API patterns fail on the memory limit first, so shrink
    # the wall clock to force the path that kills a still-running child.
    monkeypatch.setattr(regex_guard, "GUARD_TIMEOUT_SECONDS", 0.0)

    with pytest.raises(PatternTooComplex):
        regex_guard.ensure_compilable("a")


def test_wall_clock_cap_only_catches_a_hung_child():
    # The compile budget is CPU time, enforced by the kernel in the child. The
    # parent's wall clock is no second budget: on a loaded machine the child
    # alone can take seconds to start, and an ordinary pattern was reported as
    # "too complex" that way. So the cap has to leave room for that and the
    # child's CPU kill has to sit just above the compile budget.
    assert regex_guard.GUARD_TIMEOUT_SECONDS >= 10.0
    assert regex_guard.COMPILE_TIME_BUDGET_SECONDS < regex_guard.CHILD_CPU_HARD_LIMIT_SECONDS <= regex_guard.COMPILE_TIME_BUDGET_SECONDS + 2
    assert regex_guard.CHILD_CPU_SOFT_LIMIT_SECONDS == regex_guard.COMPILE_TIME_BUDGET_SECONDS
    # The kernel takes whole seconds; a fraction would silently floor the limit.
    for limit in (regex_guard.CHILD_CPU_SOFT_LIMIT_SECONDS, regex_guard.CHILD_CPU_HARD_LIMIT_SECONDS):
        assert int(limit) == limit


def test_a_slow_but_cheap_child_is_not_called_too_complex(monkeypatch):
    # The regression behind the constants above: a child that needs longer
    # than three seconds of wall clock (here: a slow start under load) but
    # reports a compile within its CPU budget is accepted. The child is
    # replaced in-process because a spawned child cannot carry a local function.
    real_pipe = multiprocessing.get_context("spawn").Pipe

    class SlowProcess:
        pid = 4242

        def __init__(self, target, args, daemon=False):
            self._child_end = args[1]

        def start(self):
            # The real child owns a duplicate of the pipe's write end, which
            # outlives the parent closing its own copy.
            kept = multiprocessing.connection.Connection(
                os.dup(self._child_end.fileno()), readable=False, writable=True
            )

            def report_late():
                time.sleep(3.5)
                kept.send(("ok", 0.0001, 3.0))
                kept.close()

            threading.Thread(target=report_late, daemon=True).start()

        def is_alive(self):
            return False

        def terminate(self):
            pass

        def join(self, timeout=None):
            pass

        def kill(self):
            pass

    class SlowContext:
        Pipe = staticmethod(real_pipe)
        Process = SlowProcess

    monkeypatch.setattr(regex_guard.multiprocessing, "get_context", lambda method: SlowContext())

    regex_guard.ensure_compilable("(")


def test_a_cpu_bound_compile_is_stopped_by_the_child():
    # The pathological patterns die on the memory limit first, so this runs the
    # guard's real child code with a compile that only burns CPU: the kernel's
    # CPU limit has to stop it after about two seconds and the guard has to
    # refuse the pattern on the child's report (or its death).
    ctx = multiprocessing.get_context("spawn")
    parent_end, child_end = ctx.Pipe(duplex=False)
    process = ctx.Process(target=regex_guard_cpu_child.cpu_bound_child, args=("a", child_end), daemon=True)
    started = time.monotonic()
    process.start()
    child_end.close()
    try:
        report = parent_end.recv() if parent_end.poll(15) else ("timeout",)
    finally:
        if process.is_alive():
            process.terminate()
        process.join(5)
        parent_end.close()
        child_end.close()

    elapsed = time.monotonic() - started
    assert 1.5 <= elapsed <= 8.0, (elapsed, report)
    # The soft limit is what stops a Python-level loop: the handler reports and
    # exits, so the verdict rests on the child's report, not on its death.
    assert report == ("failure", "CPU time budget exceeded"), report
    assert process.exitcode == 1
    with pytest.raises(PatternTooComplex):
        regex_guard._judge(report, "a")


def _insert_legacy_regex_rule(email: str, category_id: int, pattern: str) -> None:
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


def _warnings(caplog) -> list:
    return [r for r in caplog.records if r.levelno == logging.WARNING]


ENGINE_LOGGER_NAME = "app.services.rule_service"


def test_regex_timeout_is_logged_once_per_rule(client, make_user, caplog):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    upload_csv(client, token, [[f"2026-11-0{day}", "-9.99", "a" * 40 + "b"] for day in (1, 2, 3)])
    _create_rule(client, token, category_id, pattern=r"(a|aa)+$", match_type="regex")
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=ENGINE_LOGGER_NAME):
        response = client.post(f"{API}/rules/apply", headers=auth(token))

    assert response.json() == {"categorized": 0}
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert "(a|aa)+$" in warnings[0].getMessage()


def test_legacy_invalid_regex_rule_is_skipped_and_logged_once(client, make_user, caplog):
    email, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "tea"], ["2026-11-05", "-9.99", "cake"]])
    _insert_legacy_regex_rule(email, category_id, "(")
    caplog.clear()

    with caplog.at_level(logging.WARNING, logger=ENGINE_LOGGER_NAME):
        response = client.post(f"{API}/rules/apply", headers=auth(token))

    assert response.status_code == 200
    assert response.json() == {"categorized": 0}
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert client.get(f"{API}/rules/", headers=auth(token)).json()[0]["pattern"] == "("


def test_regex_is_compiled_once_per_apply_run(client, make_user, monkeypatch):
    _, token = make_user()
    category_id = create_category(client, token, "Streaming")["id"]
    upload_csv(client, token, [["2026-11-03", "-9.99", "coffee"], ["2026-11-04", "-9.99", "tea"], ["2026-11-05", "-9.99", "cake"]])
    _create_rule(client, token, category_id, pattern=r"cof+", match_type="regex")
    compiled = []
    real_compile = service_module.regex.compile
    monkeypatch.setattr(
        service_module.regex, "compile",
        lambda *args, **kwargs: (compiled.append(args[0]), real_compile(*args, **kwargs))[1],
    )

    client.post(f"{API}/rules/apply", headers=auth(token))

    assert compiled == ["cof+"]

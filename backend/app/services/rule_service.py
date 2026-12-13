"""
Rule engine — stores, retrieves, and applies categorisation rules.

Matching order:
  1. Rules sorted by priority DESC, then created_at ASC.
  2. First matching active rule wins.

Supported match types:
  - SUBSTRING: case-insensitive substring search
  - EXACT:     case-insensitive full-string comparison
  - REGEX:     case-insensitive regex search anywhere in the description
               (pattern.search, not a full match), each attempt bounded by
               REGEX_TIMEOUT_SECONDS

Lock order (app/services/lock_order.py): an apply locks the transactions it may
change before it writes any of them, and a rule that is created or updated with
an apply is touched only after that lock (the routers call lock_apply_targets).
"""

import logging
from collections.abc import Callable

import regex
from sqlalchemy.orm import Session

from app.models.rule import MatchType, Rule
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.rule import RuleCreate, RuleUpdate, validate_regex_pattern
from app.services.lock_order import lock_rows

logger = logging.getLogger(__name__)

# Upper bound for a single regex match; a pattern with catastrophic backtracking
# must not hang the request that applies the rules.
REGEX_TIMEOUT_SECONDS = 0.1


class _RegexCache:
    """State for one apply run: each rule's compiled pattern and the rules already warned about."""

    def __init__(self) -> None:
        self.patterns: dict[int, regex.Pattern | None] = {}
        self.warned: set[int] = set()


class RuleService:
    def get_all(self, db: Session, user_id: int, active_only: bool = False) -> list[Rule]:
        q = db.query(Rule).filter(Rule.user_id == user_id)
        if active_only:
            q = q.filter(Rule.is_active.is_(True))
        return q.order_by(Rule.priority.desc(), Rule.created_at.asc()).all()

    def get_by_id(self, db: Session, rule_id: int, user_id: int) -> Rule | None:
        return db.query(Rule).filter(Rule.id == rule_id, Rule.user_id == user_id).first()

    def get_by_category(self, db: Session, category_id: int, user_id: int) -> list[Rule]:
        """The user's rules pointing at the category, by id (what its delete removes)."""
        return db.query(Rule).filter(Rule.category_id == category_id, Rule.user_id == user_id).order_by(Rule.id).all()

    def create(self, db: Session, data: RuleCreate, user_id: int) -> Rule:
        # Sync endpoint -> threadpool: the compile guard spawns a child, so it
        # must run here and not in a body validator on the event loop.
        validate_regex_pattern(data.pattern, data.match_type)
        rule = Rule(**data.model_dump(), user_id=user_id)
        db.add(rule)
        db.commit()
        db.refresh(rule)
        return rule

    def update(self, db: Session, rule_id: int, data: RuleUpdate, user_id: int) -> Rule | None:
        rule = self.get_by_id(db, rule_id, user_id)
        if not rule:
            return None
        changes = data.model_dump(exclude_unset=True)
        # The schema can only check updates carrying both fields; a regex rule
        # must compile in the combination that is about to be stored. Updates
        # touching neither field skip the check, so a legacy rule with an
        # unusable stored pattern stays manageable.
        if "pattern" in changes or "match_type" in changes:
            validate_regex_pattern(changes.get("pattern", rule.pattern), changes.get("match_type", rule.match_type))
        for field, value in changes.items():
            setattr(rule, field, value)
        db.commit()
        db.refresh(rule)
        return rule

    def delete(self, db: Session, rule_id: int, user_id: int) -> bool:
        rule = self.get_by_id(db, rule_id, user_id)
        if not rule:
            return False
        db.delete(rule)
        db.commit()
        return True

    # ── Matching ─────────────────────────────────────────────────────────────

    def matches(self, rule: Rule, description: str, cache: _RegexCache | None = None) -> bool:
        desc_lower = description.lower()
        match rule.match_type:
            case MatchType.SUBSTRING:
                return rule.pattern.lower() in desc_lower
            case MatchType.EXACT:
                return rule.pattern.lower() == desc_lower
            case MatchType.REGEX:
                return self._regex_matches(rule, description, cache or _RegexCache())
            case _:
                return False

    def _regex_matches(self, rule: Rule, description: str, cache: _RegexCache) -> bool:
        if rule.id not in cache.patterns:
            # Compiled in-process and unbounded: regex_guard keeps such patterns
            # out of the database on write, but patterns stored before that guard
            # existed are still compiled here on every apply run.
            try:
                cache.patterns[rule.id] = regex.compile(rule.pattern, regex.IGNORECASE)
            except regex.error as exc:
                cache.patterns[rule.id] = None
                logger.warning("Rule %d: regex %r does not compile, treated as not matching: %s", rule.id, rule.pattern, exc)
        pattern = cache.patterns[rule.id]
        if pattern is None:
            return False
        try:
            return bool(pattern.search(description, timeout=REGEX_TIMEOUT_SECONDS))
        except TimeoutError:
            if rule.id not in cache.warned:
                cache.warned.add(rule.id)
                logger.warning(
                    "Rule %d: regex %r timed out after %gs, treated as not matching",
                    rule.id, rule.pattern, REGEX_TIMEOUT_SECONDS,
                )
            return False

    def find_matching_rule(
        self, rules: list[Rule], description: str, cache: _RegexCache | None = None
    ) -> Rule | None:
        cache = cache if cache is not None else _RegexCache()
        for rule in rules:  # already sorted by priority desc
            if rule.is_active and self.matches(rule, description, cache):
                return rule
        return None

    # ── Bulk apply ───────────────────────────────────────────────────────────

    def lock_apply_targets(self, db: Session, user_id: int, *, inbox_only: bool = True, transaction_ids: list[int] | None = None) -> None:
        """Lock, in the lock order (lock_order.py), the transactions an apply may change. An apply locks them
        first thing, and a rule that is created or updated with an apply is touched only after the router locked
        them (the apply then runs with targets_locked): the first lock of a path that reaches two tables is the
        one of the earlier table, so a rule update with its apply and an undo of a unit that spans both never
        wait for each other. The set is the apply's own query."""
        criteria = [Transaction.user_id == user_id]
        criteria.append(Transaction.status == TransactionStatus.UNCATEGORIZED if inbox_only else Transaction.status != TransactionStatus.IGNORED)
        if transaction_ids:
            criteria.append(Transaction.id.in_(transaction_ids))
        lock_rows(db, Transaction, *criteria)

    def apply_rules_to_transactions(
        self,
        db: Session,
        user_id: int,
        transaction_ids: list[int] | None = None,
        *,
        before_change: Callable[[Transaction], None] | None = None,
        targets_locked: bool = False,
    ) -> int:
        """Apply all active rules to uncategorized transactions for a user.

        `before_change`, when given, is called with each transaction right
        before it changes (the audit trail takes its "before" there).
        `targets_locked`: the caller locked the targets already (lock_apply_targets), before it
        touched a rule — the lock order of lock_order.py.
        """
        rules = self.get_all(db, user_id, active_only=True)
        if not rules:
            return 0

        if not targets_locked:
            self.lock_apply_targets(db, user_id, inbox_only=True, transaction_ids=transaction_ids)
        q = db.query(Transaction).filter(
            Transaction.user_id == user_id,
            Transaction.status == TransactionStatus.UNCATEGORIZED,
        )
        if transaction_ids:
            q = q.filter(Transaction.id.in_(transaction_ids))

        transactions = q.all()
        categorized = 0
        cache = _RegexCache()

        for txn in transactions:
            rule = self.find_matching_rule(rules, txn.description, cache)
            if rule:
                if before_change is not None:
                    before_change(txn)
                txn.category_id = rule.category_id
                txn.status = TransactionStatus.CATEGORIZED
                categorized += 1

        if categorized:
            db.commit()

        logger.info("Rule engine: %d/%d transactions categorized", categorized, len(transactions))
        return categorized

    def reapply_all_rules(
        self,
        db: Session,
        user_id: int,
        *,
        before_change: Callable[[Transaction], None] | None = None,
        targets_locked: bool = False,
    ) -> int:
        """Apply all active rules to all transactions except ignored ones, overriding existing categorizations."""
        rules = self.get_all(db, user_id, active_only=True)
        if not rules:
            return 0

        if not targets_locked:
            self.lock_apply_targets(db, user_id, inbox_only=False)
        transactions = (
            db.query(Transaction)
            .filter(Transaction.user_id == user_id, Transaction.status != TransactionStatus.IGNORED)
            .all()
        )
        updated = 0
        cache = _RegexCache()

        for txn in transactions:
            rule = self.find_matching_rule(rules, txn.description, cache)
            if rule:
                if txn.category_id != rule.category_id or txn.status != TransactionStatus.CATEGORIZED:
                    if before_change is not None:
                        before_change(txn)
                    txn.category_id = rule.category_id
                    txn.status = TransactionStatus.CATEGORIZED
                    updated += 1

        if updated:
            db.commit()

        logger.info("Rule engine (reapply): %d/%d transactions updated", updated, len(transactions))
        return updated


rule_service = RuleService()

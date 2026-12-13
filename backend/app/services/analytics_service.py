"""Analytics aggregations: spending breakdowns and recurring payment detection."""
import re
import statistics
from collections import Counter
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import extract, func
from sqlalchemy.orm import Session

from app.models.category import Category
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.analytics import RecurringPayment, SpendingEntry

TWO_PLACES = Decimal("0.01")


def _normalize_description(description: str) -> str:
    """Lower-case, digits removed, whitespace collapsed — so 'Miete 2026-01' matches 'miete'."""
    without_digits = re.sub(r"\d+", "", description.lower())
    return re.sub(r"\s+", " ", without_digits).strip()


def _is_recurring_gap(days: int) -> bool:
    """Monthly rhythm, one skipped month tolerated (52–70 days ≈ two months)."""
    return 26 <= days <= 34 or 52 <= days <= 70


def _longest_chain(txns: list) -> list:
    """Longest run of transactions whose consecutive dates follow the monthly rhythm."""
    chains: list[list] = []
    current: list = []
    for txn in txns:
        if current and not _is_recurring_gap((txn.date - current[-1].date).days):
            chains.append(current)
            current = []
        current.append(txn)
    if current:
        chains.append(current)
    return max(chains, key=len) if chains else []


class AnalyticsService:
    # ── Spending ──────────────────────────────────────────────────────────────

    def get_spending(
        self,
        db: Session,
        user_id: int,
        *,
        group_by: str = "category",
        date_from: date | None = None,
        date_to: date | None = None,
        transaction_type: str | None = None,
    ) -> list[SpendingEntry]:
        amount_sum = func.sum(Transaction.amount).label("total")
        txn_count = func.count(Transaction.id).label("cnt")

        query = db.query().filter(
            Transaction.user_id == user_id,
            Transaction.status != TransactionStatus.IGNORED,
        )
        if group_by == "category":
            query = (
                query.with_entities(
                    Transaction.category_id.label("key"),
                    Category.name.label("label"),
                    amount_sum,
                    txn_count,
                )
                .outerjoin(Category, Transaction.category_id == Category.id)
                .group_by(Transaction.category_id, Category.name)
            )
        elif group_by == "month":
            query = query.with_entities(
                extract("year", Transaction.date).label("year"),
                extract("month", Transaction.date).label("month"),
                amount_sum,
                txn_count,
            ).group_by("year", "month")
        else:  # description
            query = query.with_entities(
                func.trim(Transaction.description).label("label"),
                amount_sum,
                txn_count,
            ).group_by(func.trim(Transaction.description))

        if date_from:
            query = query.filter(Transaction.date >= date_from)
        if date_to:
            query = query.filter(Transaction.date <= date_to)
        if transaction_type == "income":
            query = query.filter(Transaction.amount > 0)
        elif transaction_type == "expense":
            query = query.filter(Transaction.amount < 0)

        rows = query.order_by(amount_sum.asc()).all()

        return [self._to_spending_entry(group_by, r) for r in rows]

    def _to_spending_entry(self, group_by: str, r) -> SpendingEntry:
        total = Decimal(str(r.total or 0)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        if group_by == "category":
            key = str(r.key) if r.key is not None else "uncategorized"
            label = r.label or "Uncategorized"
        elif group_by == "month":
            key = f"{int(r.year)}-{int(r.month):02d}"
            label = key
        else:  # description
            key = r.label
            label = r.label
        return SpendingEntry(key=key, label=label, total=total, count=r.cnt)

    # ── Recurring payments ────────────────────────────────────────────────────

    def get_recurring(
        self,
        db: Session,
        user_id: int,
        *,
        months: int = 6,
        min_occurrences: int = 3,
    ) -> list[RecurringPayment]:
        today = date.today()
        this_month = today.year * 12 + today.month - 1
        start_year, start_month = divmod(this_month - (months - 1), 12)
        txns = (
            db.query(Transaction)
            .filter(
                Transaction.user_id == user_id,
                Transaction.status != TransactionStatus.IGNORED,
                Transaction.date >= date(start_year, start_month + 1, 1),
                Transaction.date <= today,
            )
            .all()
        )

        groups: dict[str, list[Transaction]] = {}
        for txn in txns:
            groups.setdefault(_normalize_description(txn.description), []).append(txn)

        results = []
        for normalized, group in groups.items():
            entry = self._recurring_entry(normalized, group, min_occurrences)
            if entry is not None:
                results.append(entry)
        results.sort(key=lambda entry: entry.median_amount)
        return results

    def _recurring_entry(self, normalized: str, group: list[Transaction], min_occurrences: int) -> RecurringPayment | None:
        median_amount = Decimal(str(statistics.median(t.amount for t in group))).quantize(TWO_PLACES)
        tolerance = abs(median_amount) * Decimal("0.05")
        candidates = sorted(
            (t for t in group if abs(abs(t.amount) - abs(median_amount)) <= tolerance),
            key=lambda t: t.date,
        )
        chain = _longest_chain(candidates)
        if len(chain) < min_occurrences:
            return None
        distinct_months = {(t.date.year, t.date.month) for t in chain}
        if len(distinct_months) < min_occurrences:
            return None

        gaps = [(b.date - a.date).days for a, b in zip(chain, chain[1:])]
        return RecurringPayment(
            description=Counter(t.description for t in chain).most_common(1)[0][0],
            normalized_description=normalized,
            median_amount=median_amount,
            occurrences=len(chain),
            first_date=chain[0].date,
            last_date=chain[-1].date,
            average_interval_days=round(sum(gaps) / len(gaps), 1),
        )


analytics_service = AnalyticsService()

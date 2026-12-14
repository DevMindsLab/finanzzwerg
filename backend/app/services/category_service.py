from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.budget import Budget
from app.models.category import Category
from app.models.rule import Rule
from app.models.transaction import Transaction, TransactionStatus
from app.schemas.category import CategoryCreate, CategoryUpdate
from app.services.lock_order import lock_rows


class CategoryService:
    def get_all(self, db: Session, user_id: int) -> list[Category]:
        return db.query(Category).filter(Category.user_id == user_id).order_by(Category.name).all()

    def get_by_id(self, db: Session, category_id: int, user_id: int) -> Category | None:
        return (
            db.query(Category)
            .filter(Category.id == category_id, Category.user_id == user_id)
            .first()
        )

    def get_by_name(self, db: Session, name: str, user_id: int) -> Category | None:
        return (
            db.query(Category)
            .filter(Category.name == name, Category.user_id == user_id)
            .first()
        )

    def create(self, db: Session, data: CategoryCreate, user_id: int) -> Category:
        category = Category(**data.model_dump(), user_id=user_id)
        db.add(category)
        db.commit()
        db.refresh(category)
        return category

    def update(self, db: Session, category_id: int, data: CategoryUpdate, user_id: int) -> Category | None:
        category = self.get_by_id(db, category_id, user_id)
        if not category:
            return None
        for field, value in data.model_dump(exclude_unset=True).items():
            setattr(category, field, value)
        db.commit()
        db.refresh(category)
        return category

    def lock_tree(self, db: Session, category_id: int, user_id: int) -> Category | None:
        """Lock, in the lock order (lock_order.py), every row the delete of the category touches: its transactions
        (the links it unsets), its rules, its budget, then the category itself, read as it is locked — None when
        there is no such category. The database removes the rules and the budget when the category goes; taken
        one statement at a time, the delete locked the category first and those rows after it, the order an undo
        takes them in reversed. Every delete calls this right before its first write (`delete`)."""
        if self.get_by_id(db, category_id, user_id) is None:
            return None
        lock_rows(db, Transaction, Transaction.user_id == user_id, Transaction.category_id == category_id)
        lock_rows(db, Rule, Rule.user_id == user_id, Rule.category_id == category_id)
        lock_rows(db, Budget, Budget.user_id == user_id, Budget.category_id == category_id)
        lock_rows(db, Category, Category.user_id == user_id, Category.id == category_id, load=True)
        return self.get_by_id(db, category_id, user_id)

    def delete(self, db: Session, category_id: int, user_id: int, *, locked: bool = False) -> bool:
        """`locked`: an agent's request locked the tree before it captured its before-states (the router, through
        lock_tree); the locks are not taken again, the rows are the ones it holds."""
        category = self.get_by_id(db, category_id, user_id) if locked else self.lock_tree(db, category_id, user_id)
        if not category:
            return False
        linked = db.query(Transaction).filter(
            Transaction.category_id == category_id,
            Transaction.user_id == user_id,
        )
        # Categorized transactions go back to the inbox; ignored ones keep
        # their status (and still lose the link). Without the status reset
        # they ended up as "categorized without category" and were invisible
        # in the inbox.
        linked.filter(Transaction.status == TransactionStatus.CATEGORIZED).update(
            {"category_id": None, "status": TransactionStatus.UNCATEGORIZED},
            synchronize_session=False,
        )
        linked.update({"category_id": None}, synchronize_session=False)
        db.delete(category)
        db.commit()
        return True

    def get_transaction_count(self, db: Session, category_id: int, user_id: int) -> int:
        result = (
            db.query(func.count(Transaction.id))
            .filter(Transaction.category_id == category_id, Transaction.user_id == user_id)
            .scalar()
        )
        return result or 0

    def get_transactions(self, db: Session, category_id: int, user_id: int) -> list[Transaction]:
        """The user's transactions linked to the category, by id (what a delete unlinks)."""
        return (
            db.query(Transaction)
            .filter(Transaction.category_id == category_id, Transaction.user_id == user_id)
            .order_by(Transaction.id)
            .all()
        )


category_service = CategoryService()

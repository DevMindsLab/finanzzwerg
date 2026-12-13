from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    # Named, not inherited from the cluster or the role: the writes of one agent token are serialized by a row
    # lock and count, under that lock, the rows committed meanwhile (agent_writes) — only READ COMMITTED reads
    # them there; under REPEATABLE READ the transaction keeps the snapshot from before it waited for the lock.
    isolation_level="READ COMMITTED",
    # Do not inherit the cluster's client encoding: on a SQL_ASCII cluster
    # psycopg2 would refuse to encode non-ASCII text (umlauts, em dashes).
    connect_args={"client_encoding": "utf8"},
)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

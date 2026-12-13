"""The engine pins READ COMMITTED. The serialization of one token's writes relies on it (agent_writes): after its lock,
check_daily_writes counts the rows committed meanwhile; under REPEATABLE READ the transaction would keep the snapshot
from before the wait and miss them."""
from sqlalchemy import text

from app.database import engine


def test_a_connection_runs_at_read_committed():
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT current_setting('transaction_isolation')")) == "read committed"
        assert connection.get_isolation_level() == "READ COMMITTED"


def test_the_engine_names_the_isolation_level():
    """Named, not inherited: a cluster or role default of REPEATABLE READ must not change the engine's behaviour.
    The connection above reports the server's default today, which happens to be the same; only the engine's own
    setting (create_engine's isolation_level, kept here by SQLAlchemy 2.0) tells the two apart."""
    assert engine.dialect._on_connect_isolation_level == "READ COMMITTED"

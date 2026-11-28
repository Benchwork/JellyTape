"""SQLite engine and short transactions.

Tape I/O must happen outside ``session_scope``. The lock serializes writers;
holding it across a multi-gigabyte copy would block playback webhooks.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import Session, sessionmaker

from jellytape.models import Base

_engine = None
_Session: sessionmaker[Session] | None = None
_lock = threading.RLock()


def init_db(url: str) -> None:
    global _engine, _Session
    reset_db()
    connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
    engine = create_engine(url, connect_args=connect_args, future=True)

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    Base.metadata.create_all(engine)
    _migrate(engine)
    _engine = engine
    _Session = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False, future=True)


def _migrate(engine) -> None:
    """Add columns introduced after the first release without dropping data.

    ``create_all`` will not alter a table that already exists. New installs get
    the columns from the model; older ``job_queue`` tables gain them here.
    """
    if not inspect(engine).has_table("job_queue"):
        return
    present = {column["name"] for column in inspect(engine).get_columns("job_queue")}
    statements = []
    if "expected_barcode" not in present:
        statements.append("ALTER TABLE job_queue ADD COLUMN expected_barcode VARCHAR")
    if "detail" not in present:
        statements.append("ALTER TABLE job_queue ADD COLUMN detail VARCHAR")
    if not statements:
        return
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))


def reset_db() -> None:
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None


@contextmanager
def session_scope() -> Iterator[Session]:
    if _Session is None:
        raise RuntimeError("database is not initialized")
    with _lock:
        session = _Session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

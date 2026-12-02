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
    add_updated = "updated_at" not in present
    if add_updated:
        statements.append("ALTER TABLE job_queue ADD COLUMN updated_at DATETIME")
    with engine.begin() as connection:
        for statement in statements:
            connection.execute(text(statement))
        if add_updated:
            connection.execute(text("UPDATE job_queue SET updated_at = created_at WHERE updated_at IS NULL"))
        # A pending backup used to display the file's date. Once that job is
        # aimed at a cartridge, give it a queue time of its own.
        connection.execute(
            text(
                "UPDATE job_queue SET updated_at = CURRENT_TIMESTAMP "
                "WHERE status = 'pending' AND target_tape_barcode IS NOT NULL "
                "AND target_tape_barcode != '' AND updated_at = created_at"
            )
        )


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

"""SQLAlchemy engine, session factory, and database URL normalization."""

from __future__ import annotations

import threading

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool

_SQLITE_MEMORY = {"sqlite://", "sqlite:///:memory:"}

# SQLite tests share one connection. The inbound webhook, the sockets, and the
# outbound worker take this lock around each transaction so those writers do
# not interleave. Postgres row locks still decide which job is claimed.
write_lock = threading.Lock()


def normalize_database_url(url: str) -> str:
    """Accept Render's ``postgres://`` URLs and select the psycopg driver.

    SQLite URLs are left unchanged so unit tests can run without Postgres.
    """
    cleaned = url.strip()
    if not cleaned:
        raise ValueError("DATABASE_URL is required")
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg://" + cleaned[len("postgresql://") :]
    if cleaned.startswith(("postgresql+", "sqlite:", "sqlite+")):
        return cleaned
    raise ValueError("DATABASE_URL must be a PostgreSQL or SQLite URL")


def get_engine(database_url: str) -> Engine:
    url = normalize_database_url(database_url)
    connect_args: dict[str, object] = {}
    engine_kwargs: dict[str, object] = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
        connect_args["timeout"] = 30
        # A plain sqlite:// URL would otherwise open a new empty database per
        # connection. One shared connection keeps create_all visible.
        if url in _SQLITE_MEMORY:
            engine_kwargs["poolclass"] = StaticPool
    engine = create_engine(url, connect_args=connect_args, **engine_kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def get_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass

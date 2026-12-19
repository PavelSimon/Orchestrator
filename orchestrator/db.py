"""SQLite databáza (SQLAlchemy 2). Schéma je písaná tak, aby šla neskôr na PostgreSQL."""

from __future__ import annotations

import os

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


def default_db_url() -> str:
    return os.getenv("ORCH_DB_URL", "sqlite:///orchestrator.db")


def make_engine(url: str | None = None) -> Engine:
    url = url or default_db_url()
    engine = create_engine(url, connect_args={"check_same_thread": False} if url.startswith("sqlite") else {})
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _pragmas(conn, _):  # noqa: ANN001
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def init_db(engine: Engine) -> sessionmaker:
    # GUESS: v prototype vytvárame tabuľky priamo; Alembic migrácie prídu s prvou zmenou schémy.
    from . import models  # noqa: F401 – registruje tabuľky

    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)

"""PostgreSQL connection shared by migrations, readiness probes, and request handlers."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

SCHEMA_REVISION = "0003"
UNAVAILABLE = (KeyError, ValueError, SQLAlchemyError)


@lru_cache(maxsize=1)
def _engine(url: str) -> Engine:
    if make_url(url).drivername != "postgresql+psycopg":
        raise ValueError("AIPM_MEMORY_DATABASE_URL must use postgresql+psycopg")
    return create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 3})


def database_engine() -> Engine:
    return _engine(os.environ["AIPM_MEMORY_DATABASE_URL"])


def database_ready() -> bool:
    try:
        with database_engine().connect() as connection:
            return connection.scalars(text("SELECT version_num FROM alembic_version")).all() == [SCHEMA_REVISION]
    except UNAVAILABLE:
        return False


@contextmanager
def session() -> Iterator[Session]:
    """One transactional unit of work: committed on exit, rolled back on error."""
    with Session(database_engine(), expire_on_commit=False) as db, db.begin():
        yield db

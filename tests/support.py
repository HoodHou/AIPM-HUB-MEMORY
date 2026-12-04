"""Throwaway PostgreSQL database and isolated skills directory helpers for AIPM-MEMORY tests."""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx2
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

from memory import db
from memory.app import create_app
from memory.local import LOCAL, ROOT, database_url


def _server() -> str | None:
    for name in ("AIPM_MEMORY_TEST_DATABASE_URL", "AIPM_MEMORY_DATABASE_URL"):
        if os.environ.get(name):
            return os.environ[name]
    secret = LOCAL / "pg-password"
    return database_url(secret.read_text(encoding="ascii").strip()) if secret.exists() else None


@contextmanager
def temporary_database(revision: str = "head"):
    """Create a fresh migrated PostgreSQL database and isolated skill dirs, then clean up."""
    server = _server()
    if server is None:
        raise unittest.SkipTest("requires PostgreSQL: start AIPM-MEMORY db once or set AIPM_MEMORY_TEST_DATABASE_URL")
    name = f"aipm_mem_test_{uuid4().hex[:12]}"
    admin = create_engine(
        make_url(server).set(database="postgres"),
        isolation_level="AUTOCOMMIT",
        connect_args={"connect_timeout": 3},
    )
    try:
        with admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
    except OperationalError as error:
        admin.dispose()
        raise unittest.SkipTest("PostgreSQL is not reachable") from error

    url = make_url(server).set(database=name).render_as_string(hide_password=False)
    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            skills_dir = Path(tmpdir) / "skills"
            publish_dir = Path(tmpdir) / "published-skills"
            skills_dir.mkdir()
            publish_dir.mkdir()
            env = {
                "AIPM_MEMORY_DATABASE_URL": url,
                "AIPM_MEMORY_SKILLS_DIR": str(skills_dir),
                "AIPM_MEMORY_PUBLISH_DIR": str(publish_dir),
                "AIPM_MEMORY_TOKEN": "memory-test-token",
                "AIPM_MEMORY_ACTOR": "tester",
            }
            with patch.dict(os.environ, env):
                command.upgrade(Config(str(ROOT / "alembic.ini")), revision)
                yield {
                    "url": url,
                    "skills_dir": skills_dir,
                    "publish_dir": publish_dir,
                    "token": "memory-test-token",
                    "actor": "tester",
                }
    finally:
        try:
            db._engine(url).dispose()
        except Exception:
            pass
        db._engine.cache_clear()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@asynccontextmanager
async def serving_app():
    """Spin up an in-process ASGI app with lifespan active and an httpx2 AsyncClient."""
    app = create_app()
    async with app.router.lifespan_context(app), httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        base_url="http://127.0.0.1:18766",
    ) as http:
        yield app, http

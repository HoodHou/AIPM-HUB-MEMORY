"""Start the local PostgreSQL 16 database, apply Alembic migrations, and serve AIPM-MEMORY on loopback."""

import argparse
import os
import secrets
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

import uvicorn
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18766
DEFAULT_PG_PORT = 15433


def local_secret(name: str) -> str:
    """Create a secret file once in `.local/`, safe against concurrent first starts."""
    path = LOCAL / name
    if not path.exists():
        LOCAL.mkdir(mode=0o700, exist_ok=True)
        with NamedTemporaryFile(dir=LOCAL, delete=False) as pending:
            pending.write(secrets.token_urlsafe(32).encode("ascii"))
        try:
            os.link(pending.name, path)
        except FileExistsError:
            pass
        finally:
            Path(pending.name).unlink()
    value = path.read_text(encoding="ascii").strip()
    if not value:
        raise ValueError(f"Local secret is empty: {path}")
    return value


def compose(*args: str, password: str) -> None:
    subprocess.run(
        ["docker", "compose", *args],
        cwd=ROOT,
        env={**os.environ, "AIPM_MEMORY_PG_PASSWORD": password},
        check=True,
    )


def database_url(password: str, database: str = "aipm_memory") -> str:
    url = URL.create(
        "postgresql+psycopg",
        username="aipm_memory",
        password=password,
        host="127.0.0.1",
        port=DEFAULT_PG_PORT,
        database=database,
    )
    return url.render_as_string(hide_password=False)


def local_settings() -> None:
    """Load optional `AIPM_MEMORY_*` defaults from `.local/env` without overriding environment variables."""
    path = LOCAL / "env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.partition("=")
        name = name.strip()
        if separator and name.startswith("AIPM_MEMORY_"):
            os.environ.setdefault(name, value.strip())


def prepare() -> None:
    local_settings()
    if not os.environ.get("AIPM_MEMORY_DATABASE_URL"):
        password = local_secret("pg-password")
        compose("up", "-d", "--wait", "--wait-timeout", "90", "db", password=password)
        os.environ["AIPM_MEMORY_DATABASE_URL"] = database_url(password)
    if not os.environ.get("AIPM_MEMORY_TOKEN"):
        os.environ["AIPM_MEMORY_TOKEN"] = local_secret("token")
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "stop-db"], nargs="?", default="serve")
    if parser.parse_args().action == "stop-db":
        compose("stop", "db", password="unused-for-stop")
        return
    prepare()
    host = os.environ.get("AIPM_MEMORY_HOST", DEFAULT_HOST)
    port = int(os.environ.get("AIPM_MEMORY_PORT", str(DEFAULT_PORT)))
    uvicorn.run("memory.app:app", host=host, port=port)


if __name__ == "__main__":
    main()

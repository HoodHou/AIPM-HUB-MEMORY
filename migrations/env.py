from alembic import context
from sqlalchemy import text

from memory.db import database_engine

with database_engine().begin() as connection:
    # Distinct advisory lock key from AIPM-HUB so concurrent starts serialize safely.
    connection.execute(text("SELECT pg_advisory_xact_lock(1095323726, 1)"))
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()

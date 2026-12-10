"""Database connection pool and schema setup."""
import time
from contextlib import contextmanager
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from . import config

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            config.DATABASE_URL,
            min_size=1,
            max_size=max(4, config.WORKERS + 2),
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


@contextmanager
def conn():
    """A connection inside a transaction: commits on success, rolls back on error."""
    with pool().connection() as c:
        yield c


def init_schema(retries: int = 30) -> None:
    """Create tables. Retries while Postgres is still starting up (docker compose)."""
    sql = (Path(__file__).parent / "schema.sql").read_text()
    for attempt in range(retries):
        try:
            with conn() as c:
                # web and collector start together: run the schema one at a time
                c.execute("SELECT pg_advisory_xact_lock(724001)")
                c.execute(sql)
                # v4: the Today board tracks loads picked up from the day v4 first started (change it in Settings)
                c.execute("""INSERT INTO settings (key, value)
                             VALUES ('board_start', (now() AT TIME ZONE %s)::date::text) ON CONFLICT (key) DO NOTHING""",
                          (config.APP_TIMEZONE,))
            return
        except Exception as e:  # noqa: BLE001
            if attempt == retries - 1:
                raise
            print(f"Waiting for database... ({e.__class__.__name__})", flush=True)
            time.sleep(2)

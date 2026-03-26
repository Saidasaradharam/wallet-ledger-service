import asyncio
import os

import asyncpg
import pytest
import pytest_asyncio

# ---------------------------------------------------------------------------
# Set env vars HERE (conftest.py loads before test files) so that
# database.py's module-level engine is created with the correct URL.
# ---------------------------------------------------------------------------
_TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://wallet:wallet@localhost:5432/walletdb",
)
os.environ["DATABASE_URL"] = _TEST_DB_URL
os.environ.setdefault("REDIS_URL", "redis://localhost:6379")

# Raw asyncpg DSN used by direct connections in fixtures (no SQLAlchemy dialect prefix)
_ASYNCPG_DSN = _TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS wallets (
    id          UUID PRIMARY KEY,
    user_id     VARCHAR NOT NULL UNIQUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wallet_events (
    id               UUID PRIMARY KEY,
    wallet_id        UUID NOT NULL REFERENCES wallets(id) ON DELETE CASCADE,
    event_type       VARCHAR NOT NULL,
    amount           NUMERIC(18, 2) NOT NULL,
    idempotency_key  VARCHAR NOT NULL UNIQUE,
    metadata         JSONB,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_wallet_events_wallet_id_created_at
    ON wallet_events(wallet_id, created_at);
"""

# Import engine after env vars are set so it picks up the test DATABASE_URL
from app.database import engine  # noqa: E402


# ---------------------------------------------------------------------------
# Session-scoped event loop — shared across all fixtures and tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


# ---------------------------------------------------------------------------
# Session-scoped: create tables once, drop at the very end
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture(scope="session")
async def setup_database():
    conn = await asyncpg.connect(_ASYNCPG_DSN)
    try:
        await conn.execute(_CREATE_SQL)
    finally:
        await conn.close()

    yield

    # Drop after the last test
    conn = await asyncpg.connect(_ASYNCPG_DSN)
    try:
        await conn.execute("DROP TABLE IF EXISTS wallet_events")
        await conn.execute("DROP TABLE IF EXISTS wallets")
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Function-scoped: delete rows and dispose the SQLAlchemy pool after each test.
# dispose() forces the app to open fresh asyncpg connections on the next
# request, preventing "another operation is in progress" conflicts.
# ---------------------------------------------------------------------------

@pytest_asyncio.fixture(autouse=True)
async def cleanup(setup_database):
    yield  # test runs

    # 1. Delete rows via a fresh direct asyncpg connection (no SQLAlchemy)
    conn = await asyncpg.connect(_ASYNCPG_DSN)
    try:
        await conn.execute("DELETE FROM wallet_events")
        await conn.execute("DELETE FROM wallets")
    finally:
        await conn.close()

    # 2. Discard every connection in SQLAlchemy's pool so the next test
    #    gets a brand-new pool with no in-progress operations.
    await engine.dispose()

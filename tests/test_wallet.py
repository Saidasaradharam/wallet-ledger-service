"""
Integration tests for the Wallet Service.

Requirements:
  - PostgreSQL running (docker compose up -d)
  - Tests use a separate DB: walletdb_test (created automatically if it exists,
    otherwise set TEST_DATABASE_URL env var to point to an available DB).
  - By default the tests use walletdb (same as dev) with a full drop/recreate
    cycle to keep setup simple. Override via TEST_DATABASE_URL if you need isolation.
  - fakeredis is used so no real Redis connection is required.

Run with:
    pytest tests/test_wallet.py -v
"""

import os
import uuid
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# MUST set DATABASE_URL before any app module is imported, so that
# database.py's module-level create_async_engine() picks up the test URL.
# ---------------------------------------------------------------------------
_TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://wallet:wallet@localhost:5432/walletdb",
)
os.environ["DATABASE_URL"] = _TEST_DB_URL
os.environ.setdefault("REDIS_URL", "redis://localhost:6379")

import fakeredis.aioredis  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.redis_client import get_redis  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(autouse=True)
async def reset_db():
    """Drop all tables before each test so every test starts from a clean slate.
    The FastAPI lifespan (triggered by AsyncClient context) then runs create_all."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    yield


@pytest_asyncio.fixture()
async def fake_redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest_asyncio.fixture()
async def client(fake_redis):
    """HTTP client pointed at the ASGI app.
    Entering the context triggers the FastAPI lifespan which runs create_all."""

    async def override_get_redis():
        return fake_redis

    app.dependency_overrides[get_redis] = override_get_redis

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create_wallet(ac: AsyncClient, user_id: str | None = None) -> dict:
    uid = user_id or f"user-{uuid.uuid4()}"
    resp = await ac.post("/api/v1/wallets", json={"user_id": uid})
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _credit(
    ac: AsyncClient,
    wallet_id: str,
    amount: str,
    idem_key: str | None = None,
) -> dict:
    resp = await ac.post(
        f"/api/v1/wallets/{wallet_id}/credit",
        json={
            "amount": amount,
            "idempotency_key": idem_key or str(uuid.uuid4()),
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_wallet(client: AsyncClient):
    resp = await client.post("/api/v1/wallets", json={"user_id": "alice"})

    assert resp.status_code == 201
    data = resp.json()
    assert data["user_id"] == "alice"
    assert "id" in data
    assert "created_at" in data


@pytest.mark.asyncio
async def test_credit_wallet(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "200.00")

    resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")

    assert resp.status_code == 200
    assert resp.json()["balance"] == "200.00"


@pytest.mark.asyncio
async def test_debit_wallet(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "200.00")

    debit_resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/debit",
        json={"amount": "50.00", "idempotency_key": str(uuid.uuid4())},
    )
    assert debit_resp.status_code == 201

    balance_resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")
    assert balance_resp.json()["balance"] == "150.00"


@pytest.mark.asyncio
async def test_insufficient_balance(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "100.00")

    resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/debit",
        json={"amount": "200.00", "idempotency_key": str(uuid.uuid4())},
    )

    assert resp.status_code == 422
    assert "Insufficient balance" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_idempotency(client: AsyncClient):
    wallet = await _create_wallet(client)
    idem_key = str(uuid.uuid4())

    # Same idempotency_key sent twice — second call must be a no-op
    await _credit(client, wallet["id"], "200.00", idem_key=idem_key)
    await _credit(client, wallet["id"], "200.00", idem_key=idem_key)

    resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")
    assert resp.json()["balance"] == "200.00"  # not 400.00


@pytest.mark.asyncio
async def test_statement(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "200.00")

    debit_resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/debit",
        json={"amount": "50.00", "idempotency_key": str(uuid.uuid4())},
    )
    assert debit_resp.status_code == 201

    now = datetime.now(timezone.utc)
    from_date = (now - timedelta(hours=1)).isoformat()
    to_date = (now + timedelta(hours=1)).isoformat()

    resp = await client.get(
        f"/api/v1/wallets/{wallet['id']}/statement",
        params={"from_date": from_date, "to_date": to_date},
    )

    assert resp.status_code == 200
    data = resp.json()
    events = data["events"]

    assert len(events) == 2
    assert events[0]["event_type"] == "credit"
    assert events[0]["running_balance"] == "200.00"
    assert events[1]["event_type"] == "debit"
    assert events[1]["running_balance"] == "150.00"

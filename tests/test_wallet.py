"""
Integration tests for the Wallet Service.

Run with:
    docker compose up -d db
    pytest tests/test_wallet.py -v

No real Redis required — fakeredis is used.
TABLE SETUP / CLEANUP is handled entirely in conftest.py.
"""

import uuid
from datetime import datetime, timedelta, timezone

import fakeredis.aioredis
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.database import engine
from app.main import app
from app.redis_client import get_redis


# ---------------------------------------------------------------------------
# Function-scoped fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture()
async def fake_redis():
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield r
    await r.aclose()


@pytest_asyncio.fixture()
async def client(cleanup, fake_redis):
    """
    Dispose the pool BEFORE opening the client so the app starts each test
    with brand-new asyncpg connections — no stale state from previous tests.
    Depends on `cleanup` (defined in conftest.py) to guarantee ordering.
    """
    await engine.dispose()

    app.dependency_overrides[get_redis] = lambda: fake_redis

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
        json={"amount": amount, "idempotency_key": idem_key or str(uuid.uuid4())},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_create_wallet(client: AsyncClient):
    resp = await client.post("/api/v1/wallets", json={"user_id": "alice"})

    assert resp.status_code == 201
    data = resp.json()
    assert data["user_id"] == "alice"
    assert "id" in data
    assert "created_at" in data


async def test_credit_wallet(client: AsyncClient):
    wallet = await _create_wallet(client)
    tx = await _credit(client, wallet["id"], "200.00")

    assert tx["running_balance"] == "200.00"

    resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")
    assert resp.status_code == 200
    assert resp.json()["balance"] == "200.00"


async def test_debit_wallet(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "200.00")

    debit_resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/debit",
        json={"amount": "50.00", "idempotency_key": str(uuid.uuid4())},
    )
    assert debit_resp.status_code == 201
    assert debit_resp.json()["running_balance"] == "150.00"

    balance_resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")
    assert balance_resp.json()["balance"] == "150.00"


async def test_insufficient_balance(client: AsyncClient):
    wallet = await _create_wallet(client)
    await _credit(client, wallet["id"], "100.00")

    resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/debit",
        json={"amount": "200.00", "idempotency_key": str(uuid.uuid4())},
    )

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "Insufficient balance"
    assert detail["current_balance"] == 100.0
    assert detail["requested"] == 200.0


async def test_idempotency(client: AsyncClient):
    wallet = await _create_wallet(client)
    idem_key = str(uuid.uuid4())

    first = await _credit(client, wallet["id"], "200.00", idem_key=idem_key)
    assert first["is_duplicate"] is False

    # Replay with same idempotency_key
    resp = await client.post(
        f"/api/v1/wallets/{wallet['id']}/credit",
        json={"amount": "200.00", "idempotency_key": idem_key},
    )
    assert resp.status_code == 200
    assert resp.headers.get("x-idempotent-replayed") == "true"
    assert resp.json()["is_duplicate"] is True

    # Balance must be 200, not 400
    balance_resp = await client.get(f"/api/v1/wallets/{wallet['id']}/balance")
    assert balance_resp.json()["balance"] == "200.00"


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
    events = resp.json()["events"]
    assert len(events) == 2
    assert events[0]["event_type"] == "credit"
    assert events[0]["running_balance"] == "200.00"
    assert events[1]["event_type"] == "debit"
    assert events[1]["running_balance"] == "150.00"

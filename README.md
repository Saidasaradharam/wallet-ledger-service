# Wallet Service

An event-sourced wallet microservice built with **FastAPI**, **PostgreSQL**, and **Redis**.

Balances are never stored — they are derived on-demand by replaying an append-only log of credit/debit events. Every transaction is immutable and permanent, giving you a full audit trail for free.

---

## Stack

| Layer | Technology |
|---|---|
| API | FastAPI + Uvicorn |
| Database | PostgreSQL 15 (async via asyncpg + SQLAlchemy) |
| Cache / Idempotency | Redis 7 |
| Validation | Pydantic v2 |
| Tests | pytest + pytest-asyncio + httpx + fakeredis |

---

## Running Locally

### 1. Start backing services

```bash
cd wallet_service

python -m venv venv
venv\Scripts\activate

docker compose up -d
```

This starts PostgreSQL on `5432` and Redis on `6379`.

### 2. Install dependencies

```bash
pip install -r requirements.txt
```

### 3. Configure environment

```bash
.env
# Edit .env if your connection strings differ
```

### 4. Start the API

```bash
uvicorn app.main:app --reload
```

Tables are created automatically on startup. The API is available at `http://localhost:8000`.  
Interactive docs: `http://localhost:8000/docs`

---

## API Endpoints

### Health check

```bash
curl http://localhost:8000/
# {"status":"ok"}
```

### Create a wallet

```bash
curl -X POST http://localhost:8000/api/v1/wallets \
  -H "Content-Type: application/json" \
  -d '{"user_id": "alice"}'
```

### Get balance

```bash
curl http://localhost:8000/api/v1/wallets/<wallet_id>/balance
```

### Credit

```bash
curl -X POST http://localhost:8000/api/v1/wallets/<wallet_id>/credit \
  -H "Content-Type: application/json" \
  -d '{"amount": "200.00", "idempotency_key": "txn-001", "metadata": {"note": "top-up"}}'
```

### Debit

```bash
curl -X POST http://localhost:8000/api/v1/wallets/<wallet_id>/debit \
  -H "Content-Type: application/json" \
  -d '{"amount": "50.00", "idempotency_key": "txn-002"}'
# Returns 422 if balance is insufficient
```

### Statement

```bash
curl "http://localhost:8000/api/v1/wallets/<wallet_id>/statement?from_date=2024-01-01T00:00:00Z&to_date=2024-12-31T23:59:59Z"
```

Returns all events in the window with a `running_balance` field on each event showing the cumulative balance at that point.

---

## Running Tests

```bash
# Only PostgreSQL is required (fakeredis is used, no real Redis needed)
docker compose up -d db

pytest tests/test_wallet.py -v
```

To use a separate test database:

```bash
TEST_DATABASE_URL=postgresql+asyncpg://wallet:wallet@localhost:5432/walletdb_test \
  pytest tests/test_wallet.py -v
```

---

## Key Design Decisions

### Event sourcing — why no stored balance?

Every credit and debit is recorded as an immutable row in `wallet_events`. The current balance is always computed as:

```
balance = SUM(credits) − SUM(debits)
```

This means:
- The full transaction history is always available for free — no separate audit log needed.
- There is no risk of the balance column drifting out of sync with the event log.
- Historical balance at any point in time can be reconstructed by replaying events up to that timestamp.

### Idempotency

Each credit/debit request carries a client-supplied `idempotency_key`. The flow is:

1. **Fast path** — check Redis for `idem:<key>`. If present, fetch the existing event from PostgreSQL and return it immediately.
2. **Slow path** — if not in Redis, insert the event. A `UNIQUE` constraint on `idempotency_key` acts as a hard fallback: if two requests race past the Redis check simultaneously, only one insert will succeed; the other gets a DB-level uniqueness error.
3. After a successful insert, store the key in Redis with a 24-hour TTL so future retries hit the fast path.

### Race condition prevention on debit

Before computing the balance for a debit, the service acquires a row-level lock on the wallet:

```sql
SELECT * FROM wallets WHERE id = $1 FOR UPDATE
```

This serialises concurrent debits for the same wallet at the database level. The balance is computed *after* the lock is held, so two simultaneous debits cannot both read the same stale balance and both succeed when only one should.

### Why `Decimal` everywhere?

All monetary amounts use Python's `Decimal` type (mapped to `NUMERIC(18, 2)` in PostgreSQL). Floating-point arithmetic (`float`) cannot represent all decimal fractions exactly, which would silently introduce rounding errors in financial calculations.

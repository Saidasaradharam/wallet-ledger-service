import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Wallet, WalletEvent
from app.redis_client import safe_get, safe_set
from app.schemas import (
    StatementResponse,
    TransactionResponse,
    WalletResponse,
)

logger = logging.getLogger(__name__)

_IDEM_TTL = 86_400  # 24 hours in seconds


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _idem_key(idempotency_key: str) -> str:
    return f"idem:{idempotency_key}"


def _ensure_utc(dt: datetime) -> datetime:
    """Return a UTC-aware datetime regardless of whether input is naive or aware."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _event_to_response(
    event: WalletEvent,
    running_balance: Decimal | None = None,
    is_duplicate: bool = False,
) -> TransactionResponse:
    return TransactionResponse(
        id=event.id,
        wallet_id=event.wallet_id,
        event_type=event.event_type,
        amount=Decimal(str(event.amount)),
        idempotency_key=event.idempotency_key,
        metadata=event.event_metadata,
        created_at=event.created_at,
        running_balance=running_balance,
        is_duplicate=is_duplicate,
    )


async def _require_wallet(db: AsyncSession, wallet_id: uuid.UUID) -> Wallet:
    """Fetch a wallet by PK or raise HTTP 404."""
    wallet = await db.get(Wallet, wallet_id)
    if wallet is None:
        raise HTTPException(status_code=404, detail="Wallet not found")
    return wallet


async def _get_event_by_idem(db: AsyncSession, idempotency_key: str) -> WalletEvent:
    result = await db.execute(
        select(WalletEvent).where(WalletEvent.idempotency_key == idempotency_key)
    )
    return result.scalar_one()


# ---------------------------------------------------------------------------
# 1. create_wallet
# ---------------------------------------------------------------------------

async def create_wallet(db: AsyncSession, user_id: str) -> WalletResponse:
    wallet = Wallet(id=uuid.uuid4(), user_id=user_id)
    db.add(wallet)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"Wallet for user '{user_id}' already exists",
        )
    await db.refresh(wallet)
    return WalletResponse.model_validate(wallet)


# ---------------------------------------------------------------------------
# 2. get_balance
# ---------------------------------------------------------------------------

async def get_balance(db: AsyncSession, wallet_id: uuid.UUID) -> Decimal:
    await _require_wallet(db, wallet_id)

    try:
        result = await db.execute(
            select(
                func.coalesce(
                    func.sum(
                        case(
                            (WalletEvent.event_type == "credit", WalletEvent.amount),
                            else_=-WalletEvent.amount,
                        )
                    ),
                    Decimal("0"),
                )
            ).where(WalletEvent.wallet_id == wallet_id)
        )
        return Decimal(str(result.scalar_one()))
    except SQLAlchemyError as exc:
        logger.exception("DB error in get_balance for wallet %s", wallet_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc


# ---------------------------------------------------------------------------
# 3. credit
# ---------------------------------------------------------------------------

async def credit(
    db: AsyncSession,
    redis: Redis,
    wallet_id: uuid.UUID,
    amount: Decimal,
    idempotency_key: str,
    metadata: dict | None,
) -> TransactionResponse:
    # Redis fast-path — returns None gracefully if Redis is down
    cached = await safe_get(_idem_key(idempotency_key))
    if cached is not None:
        existing = await _get_event_by_idem(db, idempotency_key)
        balance = await get_balance(db, wallet_id)
        return _event_to_response(existing, running_balance=balance, is_duplicate=True)

    event = WalletEvent(
        id=uuid.uuid4(),
        wallet_id=wallet_id,
        event_type="credit",
        amount=amount,
        idempotency_key=idempotency_key,
        event_metadata=metadata,
    )
    db.add(event)

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Duplicate transaction — idempotency key already used",
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("DB error in credit for wallet %s", wallet_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    await db.refresh(event)
    balance = await get_balance(db, wallet_id)
    await safe_set(_idem_key(idempotency_key), "1", ex=_IDEM_TTL)
    return _event_to_response(event, running_balance=balance)


# ---------------------------------------------------------------------------
# 4. debit
# ---------------------------------------------------------------------------

async def debit(
    db: AsyncSession,
    redis: Redis,
    wallet_id: uuid.UUID,
    amount: Decimal,
    idempotency_key: str,
    metadata: dict | None,
) -> TransactionResponse:
    # Defensive amount check (Pydantic already enforces gt=0, but guard here too)
    if amount <= 0:
        raise HTTPException(status_code=422, detail="Amount must be greater than zero")

    # Redis fast-path — returns None gracefully if Redis is down
    cached = await safe_get(_idem_key(idempotency_key))
    if cached is not None:
        existing = await _get_event_by_idem(db, idempotency_key)
        balance = await get_balance(db, wallet_id)
        return _event_to_response(existing, running_balance=balance, is_duplicate=True)

    try:
        # Lock the wallet row to serialise concurrent debits
        result = await db.execute(
            select(Wallet).where(Wallet.id == wallet_id).with_for_update()
        )
        if result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Wallet not found")

        balance = await get_balance(db, wallet_id)
        if balance < amount:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "Insufficient balance",
                    "current_balance": float(balance),
                    "requested": float(amount),
                },
            )

        event = WalletEvent(
            id=uuid.uuid4(),
            wallet_id=wallet_id,
            event_type="debit",
            amount=amount,
            idempotency_key=idempotency_key,
            event_metadata=metadata,
        )
        db.add(event)

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(
                status_code=409,
                detail="Duplicate transaction — idempotency key already used",
            )

    except HTTPException:
        raise  # let our own HTTP exceptions pass through untouched
    except SQLAlchemyError as exc:
        await db.rollback()
        logger.exception("DB error in debit for wallet %s", wallet_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc
    except Exception as exc:
        await db.rollback()
        logger.exception("Unexpected error in debit for wallet %s", wallet_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    await db.refresh(event)
    balance = await get_balance(db, wallet_id)
    await safe_set(_idem_key(idempotency_key), "1", ex=_IDEM_TTL)
    return _event_to_response(event, running_balance=balance)


# ---------------------------------------------------------------------------
# 5. get_statement
# ---------------------------------------------------------------------------

async def get_statement(
    db: AsyncSession,
    wallet_id: uuid.UUID,
    from_date: datetime,
    to_date: datetime,
) -> StatementResponse:
    await _require_wallet(db, wallet_id)

    from_utc = _ensure_utc(from_date)
    to_utc = _ensure_utc(to_date)

    if from_utc > to_utc:
        raise HTTPException(status_code=400, detail="from_date must be before to_date")

    try:
        # Full history needed for correct cumulative running balance from wallet inception
        all_events_result = await db.execute(
            select(WalletEvent)
            .where(WalletEvent.wallet_id == wallet_id)
            .order_by(WalletEvent.created_at.asc())
        )
        all_events: list[WalletEvent] = list(all_events_result.scalars().all())
    except SQLAlchemyError as exc:
        logger.exception("DB error in get_statement for wallet %s", wallet_id)
        raise HTTPException(status_code=500, detail="Internal server error") from exc

    # Compute cumulative running balance across ALL events from inception
    running: Decimal = Decimal("0")
    running_balances: dict[uuid.UUID, Decimal] = {}
    for ev in all_events:
        if ev.event_type == "credit":
            running += Decimal(str(ev.amount))
        else:
            running -= Decimal(str(ev.amount))
        running_balances[ev.id] = running

    # Filter to the requested date window
    windowed = [
        ev for ev in all_events
        if from_utc <= _ensure_utc(ev.created_at) <= to_utc
    ]

    transactions = [
        _event_to_response(ev, running_balances[ev.id]) for ev in windowed
    ]

    return StatementResponse(
        wallet_id=wallet_id,
        from_date=from_date,
        to_date=to_date,
        events=transactions,
    )

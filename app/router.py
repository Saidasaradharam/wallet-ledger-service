import uuid
from datetime import datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from redis.asyncio import Redis

from app.database import get_db
from app.models import Wallet
from app.redis_client import get_redis
from app.schemas import (
    BalanceResponse,
    CreditRequest,
    DebitRequest,
    StatementResponse,
    TransactionResponse,
    WalletCreate,
    WalletResponse,
)
import app.service as service

router = APIRouter(prefix="/wallets", tags=["wallets"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _get_wallet_or_404(db: AsyncSession, wallet_id: uuid.UUID) -> Wallet:
    result = await db.execute(select(Wallet).where(Wallet.id == wallet_id))
    wallet = result.scalar_one_or_none()
    if wallet is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wallet not found")
    return wallet


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@router.post("", status_code=status.HTTP_201_CREATED, response_model=WalletResponse)
async def create_wallet(
    body: WalletCreate,
    db: AsyncSession = Depends(get_db),
) -> WalletResponse:
    return await service.create_wallet(db, body.user_id)


@router.get("/{wallet_id}/balance", response_model=BalanceResponse)
async def get_balance(
    wallet_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> BalanceResponse:
    await _get_wallet_or_404(db, wallet_id)
    balance: Decimal = await service.get_balance(db, wallet_id)
    return BalanceResponse(wallet_id=wallet_id, balance=balance)


@router.post(
    "/{wallet_id}/credit",
    status_code=status.HTTP_201_CREATED,
    response_model=TransactionResponse,
)
async def credit_wallet(
    wallet_id: uuid.UUID,
    body: CreditRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> TransactionResponse:
    await _get_wallet_or_404(db, wallet_id)
    result = await service.credit(
        db=db,
        redis=redis,
        wallet_id=wallet_id,
        amount=body.amount,
        idempotency_key=body.idempotency_key,
        metadata=body.metadata,
    )
    if result.is_duplicate:
        response.status_code = status.HTTP_200_OK
        response.headers["X-Idempotent-Replayed"] = "true"
    return result


@router.post(
    "/{wallet_id}/debit",
    status_code=status.HTTP_201_CREATED,
    response_model=TransactionResponse,
)
async def debit_wallet(
    wallet_id: uuid.UUID,
    body: DebitRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> TransactionResponse:
    await _get_wallet_or_404(db, wallet_id)
    result = await service.debit(
        db=db,
        redis=redis,
        wallet_id=wallet_id,
        amount=body.amount,
        idempotency_key=body.idempotency_key,
        metadata=body.metadata,
    )
    if result.is_duplicate:
        response.status_code = status.HTTP_200_OK
        response.headers["X-Idempotent-Replayed"] = "true"
    return result


@router.get("/{wallet_id}/statement", response_model=StatementResponse)
async def get_statement(
    wallet_id: uuid.UUID,
    from_date: datetime = Query(..., description="Start of date range (ISO 8601)"),
    to_date: datetime = Query(..., description="End of date range (ISO 8601)"),
    db: AsyncSession = Depends(get_db),
) -> StatementResponse:
    await _get_wallet_or_404(db, wallet_id)
    return await service.get_statement(db, wallet_id, from_date, to_date)

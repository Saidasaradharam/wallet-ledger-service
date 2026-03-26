from datetime import datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class WalletCreate(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    user_id: str


class WalletResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: str
    created_at: datetime


class CreditRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    amount: Decimal = Field(..., gt=0)
    idempotency_key: str
    metadata: dict | None = None


class DebitRequest(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    amount: Decimal = Field(..., gt=0)
    idempotency_key: str
    metadata: dict | None = None


class TransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    wallet_id: UUID
    event_type: str
    amount: Decimal
    idempotency_key: str
    metadata: dict | None = None
    created_at: datetime
    running_balance: Decimal | None = None
    is_duplicate: bool = False


class BalanceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    wallet_id: UUID
    balance: Decimal


class StatementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    wallet_id: UUID
    from_date: datetime
    to_date: datetime
    events: list[TransactionResponse]

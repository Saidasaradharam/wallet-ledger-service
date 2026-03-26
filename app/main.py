import logging

from dotenv import load_dotenv

load_dotenv()  # must be first — before Settings() reads os.environ

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    database_url: str
    redis_url: str


settings = Settings()


# ---------------------------------------------------------------------------
# Lifespan: startup / shutdown
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Import here to avoid circular imports at module level
    from app.database import engine, Base
    from app.redis_client import close_redis
    import app.models  # noqa: F401 — ensure models are registered on Base

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    yield

    await close_redis()
    await engine.dispose()


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(title="Wallet Service", lifespan=lifespan)

from app.router import router  # noqa: E402 — must come after app definition
app.include_router(router, prefix="/api/v1")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all: prevents raw SQLAlchemy / asyncpg exceptions leaking to the client."""
    logger.exception("Unhandled exception on %s %s", request.method, request.url)
    return JSONResponse(
        status_code=500,
        content={"detail": "An unexpected error occurred"},
    )


@app.get("/")
async def health_check():
    return {"status": "ok"}

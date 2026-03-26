import logging
import os

from dotenv import load_dotenv
from redis.asyncio import Redis

load_dotenv()

logger = logging.getLogger(__name__)

REDIS_URL = os.environ["REDIS_URL"]

# Single client instance created at module load time (reused across requests)
_redis_client: Redis = Redis.from_url(REDIS_URL, decode_responses=True)


async def get_redis() -> Redis:
    """FastAPI dependency that returns the shared async Redis client."""
    return _redis_client


async def close_redis() -> None:
    """Call this on application shutdown to cleanly close the connection pool."""
    await _redis_client.aclose()


# ---------------------------------------------------------------------------
# Safe wrappers — Redis calls that degrade gracefully if Redis is unavailable.
# The DB unique constraint on idempotency_key is the authoritative fallback.
# ---------------------------------------------------------------------------

async def safe_get(key: str) -> str | None:
    """Return the cached value or None if Redis is unavailable."""
    try:
        return await _redis_client.get(key)
    except Exception as exc:
        logger.warning("Redis GET failed for key '%s': %s", key, exc)
        return None


async def safe_set(key: str, value: str, ex: int | None = None) -> None:
    """Set a key in Redis, silently skip if Redis is unavailable."""
    try:
        await _redis_client.set(key, value, ex=ex)
    except Exception as exc:
        logger.warning("Redis SET failed for key '%s': %s", key, exc)

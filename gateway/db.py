from __future__ import annotations

import asyncio
import logging

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from gateway.config import get_settings
from gateway.models import Base

logger = logging.getLogger(__name__)
settings = get_settings()

engine = create_async_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=10,
    pool_timeout=10,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def init_db(max_wait_seconds: int = 30) -> None:
    """Create tables, tolerating a database that is still starting up."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait_seconds
    while True:
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            logger.info("database schema ready")
            return
        except Exception as exc:  # pragma: no cover - startup retry path
            if loop.time() >= deadline:
                raise
            logger.warning("database not ready (%s), retrying", exc.__class__.__name__)
            await asyncio.sleep(1.0)


async def dispose_db() -> None:
    await engine.dispose()

"""Async engine + session factory.

Engine is process-singleton; tests get a fresh in-memory engine via
`create_engine(url, ...)` and dispose it at teardown.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.config import get_settings

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_engine(url: str | None = None, *, echo: bool = False) -> AsyncEngine:
    """Create (and store) a new async engine. Disposes any prior engine."""
    global _engine, _session_factory
    if _engine is not None:
        # Caller must dispose explicitly; we don't fire-and-forget async work here.
        raise RuntimeError(
            "Engine already initialised. Call dispose_engine() first."
        )
    target_url = url or get_settings().database_url
    _engine = create_async_engine(target_url, echo=echo, future=True)
    _session_factory = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("Engine not initialised. Call create_engine() first.")
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        raise RuntimeError("Engine not initialised. Call create_engine() first.")
    return _session_factory


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Helper for tests: build a session factory bound to an arbitrary engine."""
    return async_sessionmaker(engine, expire_on_commit=False)


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _session_factory = None


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Async context manager around a session with commit/rollback semantics."""
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise

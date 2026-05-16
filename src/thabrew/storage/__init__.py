"""Storage layer — async SQLAlchemy models, engine/session factories.

Schema is the source of truth for inter-module persistence. See
docs/04-data-schema.md.
"""

from thabrew.storage.db import (
    create_engine,
    create_session_factory,
    dispose_engine,
    get_engine,
    get_session_factory,
    session_scope,
)
from thabrew.storage.models import (
    Base,
    BotState,
    BotStatus,
    Candle,
    EquitySnapshot,
    FundingRate,
    LLMCall,
    Position,
    Signal,
    SystemEvent,
    Trade,
    UniverseSnapshot,
)
from thabrew.storage.system_events import write_system_event

__all__ = [
    "Base",
    "BotState",
    "BotStatus",
    "Candle",
    "EquitySnapshot",
    "FundingRate",
    "LLMCall",
    "Position",
    "Signal",
    "SystemEvent",
    "Trade",
    "UniverseSnapshot",
    "create_engine",
    "create_session_factory",
    "dispose_engine",
    "get_engine",
    "get_session_factory",
    "session_scope",
    "write_system_event",
]

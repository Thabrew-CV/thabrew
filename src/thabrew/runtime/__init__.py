"""Phase 5 runtime — composes scanner, risk, execution, monitoring.

Modules:
  - `account_state.py`  — builds AccountState snapshots for the risk manager.
  - `dispatcher.py`     — routes signals to live or paper ExchangeClient.
  - `paper_bracket_watcher.py` — polls mids, fires stops/TPs on PaperClient.
  - `drawdown.py`       — drawdown-halt orchestrator.
  - `trade_loop.py`     — composed signal-to-order pipeline driving the bot.
"""

from thabrew.runtime.account_state import build_account_state
from thabrew.runtime.dispatcher import VenueDispatcher
from thabrew.runtime.drawdown import DrawdownHaltOrchestrator
from thabrew.runtime.paper_bracket_watcher import PaperBracketWatcher
from thabrew.runtime.trade_loop import TradeLoop

__all__ = [
    "DrawdownHaltOrchestrator",
    "PaperBracketWatcher",
    "TradeLoop",
    "VenueDispatcher",
    "build_account_state",
]

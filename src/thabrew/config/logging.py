"""Structured logging — structlog → JSON lines, one file per component.

All log files are named `thabrew-<component>.jsonl` under settings.log_dir.
Stdout/stderr are intentionally not used (Phase 1 acceptance requires logs
go to files only). To debug interactively, `tail -f` the relevant file.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import IO

import structlog
from structlog.typing import Processor

_configured_component: str | None = None
_log_file_handle: IO[str] | None = None


def configure_logging(
    component: str,
    log_dir: Path | str = "./logs",
    level: str = "INFO",
) -> None:
    """Configure structlog + stdlib logging for a given component.

    Call once at process startup. Idempotent: re-calling with the same
    component is a no-op; with a different component reopens the file.
    """
    global _configured_component, _log_file_handle

    log_dir_path = Path(log_dir)
    log_dir_path.mkdir(parents=True, exist_ok=True)
    log_file = log_dir_path / f"thabrew-{component}.jsonl"

    # Close prior handle if we're re-configuring with a new component.
    if _log_file_handle is not None and _configured_component != component:
        import contextlib

        with contextlib.suppress(Exception):
            _log_file_handle.close()
        _log_file_handle = None

    if _configured_component == component and _log_file_handle is not None:
        return

    # Line-buffered append. Each log line is one JSON object; partial writes
    # don't corrupt prior lines because we always write a full line + newline.
    _log_file_handle = log_file.open("a", encoding="utf-8", buffering=1)
    _configured_component = component

    level_int = getattr(logging, level.upper(), logging.INFO)

    # Route stdlib logging records through structlog so libraries (sqlalchemy,
    # httpx, ccxt) emit JSON too. No stdout/stderr handlers — file only.
    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level_int),
        context_class=dict,
        logger_factory=structlog.WriteLoggerFactory(file=_log_file_handle),
        cache_logger_on_first_use=True,
    )

    # Hook stdlib logging into structlog formatter, routed to same file.
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stdlib_handler = logging.StreamHandler(stream=_log_file_handle)
    stdlib_handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            processor=structlog.processors.JSONRenderer(),
            foreign_pre_chain=shared_processors,
        )
    )
    root.addHandler(stdlib_handler)
    root.setLevel(level_int)

    # Silence noisy library loggers below WARNING by default.
    for noisy in ("httpx", "httpcore", "asyncio", "ccxt"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound logger. `name` becomes the `logger` field in JSON output."""
    return structlog.get_logger(name) if name else structlog.get_logger()


def _emergency_stderr_logger() -> structlog.stdlib.BoundLogger:
    """Fallback for catastrophic startup failures before configure_logging runs.

    Writes plain text to stderr. Never use in normal operation.
    """
    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.dev.ConsoleRenderer(colors=False),
        ],
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
    )
    return structlog.get_logger("thabrew.emergency")


# Re-exported for convenience in scripts that need the raw handle.
def _current_log_file() -> Path | None:
    if _log_file_handle is None:
        return None
    name = getattr(_log_file_handle, "name", None)
    return Path(name) if name else None


__all__ = ["configure_logging", "get_logger"]

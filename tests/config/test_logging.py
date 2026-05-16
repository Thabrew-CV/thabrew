"""Tests for thabrew.config.logging."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from thabrew.config import logging as thabrew_logging
from thabrew.config.logging import configure_logging, get_logger


@pytest.fixture(autouse=True)
def _reset_logging_state():
    """Reset module-level state between tests so each gets a clean handle."""
    import contextlib

    thabrew_logging._configured_component = None
    if thabrew_logging._log_file_handle is not None:
        with contextlib.suppress(Exception):
            thabrew_logging._log_file_handle.close()
        thabrew_logging._log_file_handle = None
    yield
    if thabrew_logging._log_file_handle is not None:
        with contextlib.suppress(Exception):
            thabrew_logging._log_file_handle.close()
        thabrew_logging._log_file_handle = None
    thabrew_logging._configured_component = None
    # Strip the file handler the test installed on the root logger.
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)


def test_configure_creates_log_file_with_component_name(tmp_path: Path) -> None:
    configure_logging("test-component", log_dir=tmp_path, level="INFO")
    expected = tmp_path / "thabrew-test-component.jsonl"
    assert expected.exists()


def test_logged_lines_are_valid_json(tmp_path: Path) -> None:
    configure_logging("unit", log_dir=tmp_path, level="DEBUG")
    log = get_logger("my.module")
    log.info("hello", x=1, y="two")
    log.warning("careful", reason="just because")

    log_file = tmp_path / "thabrew-unit.jsonl"
    lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) >= 2

    first = json.loads(lines[0])
    assert first["event"] == "hello"
    assert first["x"] == 1
    assert first["y"] == "two"
    assert first["level"] == "info"
    assert "timestamp" in first


def test_level_filtering(tmp_path: Path) -> None:
    configure_logging("levels", log_dir=tmp_path, level="WARNING")
    log = get_logger()
    log.debug("hidden")
    log.info("also hidden")
    log.warning("visible")

    log_file = tmp_path / "thabrew-levels.jsonl"
    lines = [
        json.loads(ln)
        for ln in log_file.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    events = [entry["event"] for entry in lines]
    assert "hidden" not in events
    assert "also hidden" not in events
    assert "visible" in events


def test_no_handlers_write_to_stdout_or_stderr(tmp_path: Path, capsys) -> None:
    configure_logging("quiet", log_dir=tmp_path, level="DEBUG")
    log = get_logger()
    log.error("should-not-appear-on-tty", code=42)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_log_dir_created_if_missing(tmp_path: Path) -> None:
    nested = tmp_path / "nested" / "logs"
    assert not nested.exists()
    configure_logging("mkdir", log_dir=nested, level="INFO")
    assert nested.exists()
    assert (nested / "thabrew-mkdir.jsonl").exists()


def test_stdlib_logging_routed_to_same_file(tmp_path: Path) -> None:
    """Library logs (e.g. sqlalchemy) should land in the same JSONL file."""
    configure_logging("stdlib", log_dir=tmp_path, level="INFO")
    logging.getLogger("some.library").info("library message")

    log_file = tmp_path / "thabrew-stdlib.jsonl"
    contents = log_file.read_text(encoding="utf-8")
    assert "library message" in contents


def test_reconfigure_with_same_component_is_noop(tmp_path: Path) -> None:
    configure_logging("noop", log_dir=tmp_path, level="INFO")
    handle1 = thabrew_logging._log_file_handle
    configure_logging("noop", log_dir=tmp_path, level="INFO")
    handle2 = thabrew_logging._log_file_handle
    assert handle1 is handle2

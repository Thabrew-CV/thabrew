"""Golden-file helpers.

Pin string outputs (prompts) and JSON outputs (parsed proposals) so prompt
or schema drift surfaces in PR diff, not in production.

Regenerate every golden with::

    THABREW_UPDATE_GOLDENS=1 pytest tests/llm

Or one file at a time by tweaking the path and re-running the relevant
test. Goldens live alongside the test files in `tests/llm/goldens/`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

_GOLDEN_DIR = Path(__file__).parent / "goldens"
_UPDATE_FLAG = "THABREW_UPDATE_GOLDENS"


def _should_update() -> bool:
    return os.environ.get(_UPDATE_FLAG, "").lower() in ("1", "true", "yes")


def assert_golden_text(name: str, actual: str) -> None:
    """Compare `actual` against the file at `tests/llm/goldens/<name>`.

    When `THABREW_UPDATE_GOLDENS=1`, writes the file and returns. When
    not set: raises AssertionError on mismatch with a head-of-diff
    summary so the failure is actionable in CI.
    """
    path = _GOLDEN_DIR / name
    if _should_update():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(actual, encoding="utf-8")
        return
    if not path.exists():
        raise AssertionError(
            f"golden file missing: {path}\n"
            f"Run: {_UPDATE_FLAG}=1 pytest <test> -k <name> -- "
            f"to create it from current output."
        )
    expected = path.read_text(encoding="utf-8")
    if expected != actual:
        raise AssertionError(_diff_message(path, expected, actual))


def assert_golden_json(name: str, actual: Any) -> None:
    """JSON variant — serialises `actual` with stable formatting before
    comparison so dict-key order or trailing-whitespace doesn't bite."""
    serialised = json.dumps(actual, indent=2, sort_keys=True, default=_json_default)
    # Trailing newline so editors that "fix on save" don't churn the file.
    if not serialised.endswith("\n"):
        serialised += "\n"
    assert_golden_text(name, serialised)


def _json_default(obj: Any) -> Any:
    """Fallback serialiser for datetime, Pydantic models, etc."""
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    raise TypeError(f"unserialisable: {type(obj).__name__}")


def _diff_message(path: Path, expected: str, actual: str) -> str:
    # Cheap line-by-line diff — the first differing line is usually
    # enough to point at the change. Full diffs are noisy in CI logs;
    # operator can regen + git-diff locally for the full picture.
    exp_lines = expected.splitlines()
    act_lines = actual.splitlines()
    diff_idx = None
    for i, (a, b) in enumerate(zip(exp_lines, act_lines, strict=False)):
        if a != b:
            diff_idx = i
            break
    if diff_idx is None and len(exp_lines) != len(act_lines):
        diff_idx = min(len(exp_lines), len(act_lines))
    head = ""
    if diff_idx is not None:
        head = (
            f"first diff at line {diff_idx + 1}:\n"
            f"  - expected: {exp_lines[diff_idx] if diff_idx < len(exp_lines) else '(EOF)'}\n"
            f"  + actual:   {act_lines[diff_idx] if diff_idx < len(act_lines) else '(EOF)'}\n"
        )
    return (
        f"golden mismatch for {path.name}\n"
        f"  expected_len={len(expected)} actual_len={len(actual)}\n"
        f"{head}"
        f"Regenerate with {_UPDATE_FLAG}=1 pytest <test>."
    )


__all__ = ["assert_golden_json", "assert_golden_text"]

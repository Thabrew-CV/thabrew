"""Tests for `thabrew.llm.triage.TriageGate`.

The gate is a cheap Haiku pre-screen between the pre-filter and the
expensive multi-angle pass. It uses a fake LLMClient (duck-typed) so no
network or DB is involved.

Covered:
  - disabled -> passthrough (no LLM call).
  - empty input -> empty output (no LLM call).
  - keeps only the indices the model returns; ignores junk indices.
  - max_keep cap.
  - fail-closed: any client error -> empty list (skip this scan).
  - the call pins the Haiku model + purpose="triage".
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest

from thabrew.llm.schemas import FeedItem
from thabrew.llm.triage import TriageGate


@dataclass
class _FakeResult:
    args: dict[str, Any]


class _FakeClient:
    """Records call kwargs; returns a canned keep_indices payload or raises."""

    def __init__(
        self,
        *,
        keep_indices: list[Any] | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._keep = keep_indices if keep_indices is not None else []
        self._raises = raises

    async def call(self, **kwargs: Any) -> _FakeResult:
        self.calls.append(dict(kwargs))
        if self._raises is not None:
            raise self._raises
        return _FakeResult(args={"keep_indices": self._keep})


def _item(i: int) -> FeedItem:
    return FeedItem(
        id=f"item-{i}",
        type="news",
        timestamp=datetime.now(UTC),
        symbols=["BTC"],
        content=f"headline number {i}",
        source="coindesk",
    )


def _items(n: int) -> list[FeedItem]:
    return [_item(i) for i in range(n)]


async def test_disabled_is_passthrough_no_call():
    client = _FakeClient(keep_indices=[0])
    gate = TriageGate(client=client, model="claude-haiku-4-5", enable=False)
    items = _items(3)
    out = await gate.select(items)
    assert out == items          # unchanged
    assert client.calls == []    # no LLM call when disabled


async def test_empty_input_no_call():
    client = _FakeClient(keep_indices=[0, 1])
    gate = TriageGate(client=client, model="claude-haiku-4-5")
    out = await gate.select([])
    assert out == []
    assert client.calls == []


async def test_keeps_selected_indices():
    client = _FakeClient(keep_indices=[0, 2])
    gate = TriageGate(client=client, model="claude-haiku-4-5")
    items = _items(4)
    out = await gate.select(items)
    assert [i.id for i in out] == ["item-0", "item-2"]
    # The call pinned Haiku + the triage purpose.
    assert client.calls[0]["model_override"] == "claude-haiku-4-5"
    assert client.calls[0]["purpose"] == "triage"


async def test_ignores_out_of_range_and_garbage_indices():
    client = _FakeClient(keep_indices=[1, 99, -3, "x", None, 1])
    gate = TriageGate(client=client, model="claude-haiku-4-5")
    items = _items(3)
    out = await gate.select(items)
    # Only the valid, in-range, de-duped index 1 survives.
    assert [i.id for i in out] == ["item-1"]


async def test_max_keep_cap():
    client = _FakeClient(keep_indices=[0, 1, 2, 3, 4])
    gate = TriageGate(client=client, model="claude-haiku-4-5", max_keep=2)
    out = await gate.select(_items(5))
    assert len(out) == 2
    assert [i.id for i in out] == ["item-0", "item-1"]


async def test_fail_closed_on_client_error():
    client = _FakeClient(raises=RuntimeError("anthropic down"))
    gate = TriageGate(client=client, model="claude-haiku-4-5")
    out = await gate.select(_items(3))
    assert out == []             # fail-closed: skip deep analysis this scan
    assert len(client.calls) == 1  # it did attempt the call


async def test_empty_keep_returns_nothing():
    client = _FakeClient(keep_indices=[])
    gate = TriageGate(client=client, model="claude-haiku-4-5")
    out = await gate.select(_items(3))
    assert out == []             # nothing tradeable this batch — correct


def test_invalid_max_keep_rejected():
    with pytest.raises(ValueError, match="max_keep"):
        TriageGate(client=_FakeClient(), model="claude-haiku-4-5", max_keep=0)

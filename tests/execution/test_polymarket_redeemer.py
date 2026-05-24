"""Tests for thabrew.execution.polymarket_redeemer (CLOB V2 on-chain redeem).

web3 is never touched: a fake `_ChainLike` is injected. This proves the
redeemer + gas preflight run with web3 NOT installed — the real adapter
lives only in `build_real_chain_adapter`, which these tests don't exercise.
"""

from __future__ import annotations

from typing import Any

import pytest

from thabrew.execution.polymarket_redeemer import (
    GasTooLowError,
    build_redeemer,
)


class FakeChain:
    def __init__(self, *, gas_wei: int) -> None:
        self._gas = gas_wei
        self.redeem_calls: list[dict[str, Any]] = []
        self.receipt: dict[str, Any] = {
            "tx_hash": "0xdeadbeef", "status": 1, "block": 123,
        }

    def gas_balance_wei(self) -> int:
        return self._gas

    def redeem_positions(self, **kwargs: Any) -> dict[str, Any]:
        self.redeem_calls.append(kwargs)
        return self.receipt


_FLOOR = 20_000_000_000_000_000  # 0.02 POL in wei


class TestRedeemer:
    async def test_redeems_with_binary_index_sets(self):
        chain = FakeChain(gas_wei=_FLOOR * 5)
        redeem = build_redeemer(chain=chain, min_gas_wei=_FLOOR)
        out = await redeem("0xcond")
        assert out["status"] == 1 and out["tx_hash"] == "0xdeadbeef"
        assert len(chain.redeem_calls) == 1
        call = chain.redeem_calls[0]
        assert call["condition_id"] == "0xcond"
        assert call["index_sets"] == [1, 2]            # both binary slots
        assert call["parent_collection_id"] == "0x" + "00" * 32
        # pUSD collateral by default.
        assert call["collateral"].lower().startswith("0xc011a7")

    async def test_gas_too_low_raises_and_alerts(self):
        chain = FakeChain(gas_wei=_FLOOR - 1)
        events: list[tuple[str, dict]] = []

        async def alert(event: str, payload: dict) -> None:
            events.append((event, payload))

        redeem = build_redeemer(chain=chain, min_gas_wei=_FLOOR, alert=alert)
        with pytest.raises(GasTooLowError):
            await redeem("0xcond")
        # No tx attempted; operator alerted.
        assert chain.redeem_calls == []
        assert events and events[0][0] == "polymarket_gas_too_low"
        assert events[0][1]["condition_id"] == "0xcond"

    async def test_gas_exactly_at_floor_proceeds(self):
        chain = FakeChain(gas_wei=_FLOOR)
        redeem = build_redeemer(chain=chain, min_gas_wei=_FLOOR)
        await redeem("0xcond")
        assert len(chain.redeem_calls) == 1

    async def test_custom_collateral_passed_through(self):
        chain = FakeChain(gas_wei=_FLOOR * 5)
        redeem = build_redeemer(
            chain=chain, min_gas_wei=_FLOOR, collateral="0xABCDEF",
        )
        await redeem("0xcond")
        assert chain.redeem_calls[0]["collateral"] == "0xABCDEF"

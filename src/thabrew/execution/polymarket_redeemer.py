"""On-chain CTF redemption for resolved Polymarket positions (CLOB V2).

When a market resolves, winning outcome shares are redeemed back to pUSD
collateral on-chain via the Conditional Tokens Framework's
``redeemPositions``. This module provides the ``Redeemer`` the
``PolymarketTradingClient`` delegates to (it was ``None`` before — every
redeem raised ``NotImplementedError``; audit CR4).

Design mirrors ``polymarket_client.py``: all web3/chain interaction is
isolated behind the ``_ChainLike`` adapter (plain-typed). Tests inject a
fake; production builds a ``_RealChainAdapter`` in
``build_real_chain_adapter`` which lazily imports ``web3`` so the module +
its tests run with web3 NOT installed.

Gas preflight (audit CR4): redemption costs POL gas. If the wallet's POL
balance is below the floor, the redeemer **raises** (and alerts) rather
than sending a doomed tx — the reconciler then leaves the position open
and retries on the next pass once the operator tops up gas.

Addresses (Polygon mainnet, V2 — docs/POLYMARKET-V2-MIGRATION.md):
  - pUSD collateral: 0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB
  - ConditionalTokens (CTF): 0x4D97DCd97eC945f40cF65F87097ACe5EA0476045

Scope: normal (non-neg-risk) binary markets via the standard CTF
``redeemPositions(collateral, parentCollectionId, conditionId, indexSets)``
with ``indexSets=[1, 2]`` (both binary slots). Neg-risk markets redeem
through the NegRiskAdapter with a different signature; detected-and-deferred
(raises) rather than mis-redeemed — a follow-up once the binary path is
validated by the operator-present $1 test.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

_log = logging.getLogger(__name__)

# Polygon mainnet, CLOB V2.
PUSD_COLLATERAL = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
_ZERO_BYTES32 = "0x" + "00" * 32
# Binary market: slot 0 -> index set 1 (YES), slot 1 -> index set 2 (NO).
# Redeeming with both claims whatever winning shares the wallet holds.
_BINARY_INDEX_SETS = (1, 2)

AlertCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class GasTooLowError(RuntimeError):
    """Raised when the wallet lacks the POL to send a redemption tx."""


class _ChainLike(Protocol):
    """Plain-typed chain surface the redeemer needs. The real adapter maps
    these to web3 calls; tests implement it directly (no web3 needed)."""

    def gas_balance_wei(self) -> int: ...

    def redeem_positions(
        self,
        *,
        condition_id: str,
        collateral: str,
        parent_collection_id: str,
        index_sets: list[int],
    ) -> dict[str, Any]: ...


def build_redeemer(
    *,
    chain: _ChainLike,
    min_gas_wei: int,
    collateral: str = PUSD_COLLATERAL,
    alert: AlertCallback | None = None,
) -> Callable[[str], Awaitable[dict[str, Any]]]:
    """Build the ``Redeemer`` closure (condition_id -> on-chain redeem).

    Runs a gas preflight first: if the wallet's POL is below ``min_gas_wei``
    it alerts and raises ``GasTooLowError`` (so the reconciler keeps the
    position open and retries later) instead of broadcasting a tx that would
    revert out-of-gas.
    """

    async def redeem(condition_id: str) -> dict[str, Any]:
        bal = await asyncio.to_thread(chain.gas_balance_wei)
        if bal < min_gas_wei:
            msg = (
                f"insufficient POL gas for redemption: {bal} wei < "
                f"{min_gas_wei} wei floor"
            )
            _log.error("polymarket_gas_too_low %s condition=%s", msg, condition_id)
            if alert is not None:
                await alert("polymarket_gas_too_low", {
                    "balance_wei": bal,
                    "min_wei": min_gas_wei,
                    "condition_id": condition_id,
                })
            raise GasTooLowError(msg)
        receipt = await asyncio.to_thread(
            chain.redeem_positions,
            condition_id=condition_id,
            collateral=collateral,
            parent_collection_id=_ZERO_BYTES32,
            index_sets=list(_BINARY_INDEX_SETS),
        )
        _log.info(
            "polymarket_redeemed condition=%s tx=%s status=%s",
            condition_id, receipt.get("tx_hash"), receipt.get("status"),
        )
        return receipt

    return redeem


_CTF_REDEEM_ABI = [
    {
        "inputs": [
            {"name": "collateralToken", "type": "address"},
            {"name": "parentCollectionId", "type": "bytes32"},
            {"name": "conditionId", "type": "bytes32"},
            {"name": "indexSets", "type": "uint256[]"},
        ],
        "name": "redeemPositions",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    }
]


def build_real_chain_adapter(
    *,
    private_key: str,
    rpc_url: str,
    ctf_address: str = CTF_ADDRESS,
    chain_id: int = 137,
    tx_timeout_s: int = 180,
) -> _ChainLike:
    """Build the real web3-backed chain adapter. Lazily imports ``web3`` /
    ``eth_account`` so the module is import-safe without them (only the
    ``polymarket`` extra installs them)."""
    from eth_account import Account  # type: ignore[import-not-found]
    from web3 import Web3  # type: ignore[import-not-found]

    w3 = Web3(Web3.HTTPProvider(rpc_url))
    account = Account.from_key(private_key)
    ctf = w3.eth.contract(
        address=Web3.to_checksum_address(ctf_address), abi=_CTF_REDEEM_ABI,
    )

    def _b32(hex_str: str) -> bytes:
        return bytes.fromhex(hex_str[2:] if hex_str.startswith("0x") else hex_str)

    class _RealChainAdapter:
        def gas_balance_wei(self) -> int:
            return int(w3.eth.get_balance(account.address))

        def redeem_positions(
            self, *, condition_id: str, collateral: str,
            parent_collection_id: str, index_sets: list[int],
        ) -> dict[str, Any]:
            fn = ctf.functions.redeemPositions(
                Web3.to_checksum_address(collateral),
                _b32(parent_collection_id),
                _b32(condition_id),
                list(index_sets),
            )
            tx = fn.build_transaction({
                "from": account.address,
                "nonce": w3.eth.get_transaction_count(account.address),
                "chainId": chain_id,
            })
            signed = account.sign_transaction(tx)
            tx_hash = w3.eth.send_raw_transaction(signed.raw_transaction)
            receipt = w3.eth.wait_for_transaction_receipt(
                tx_hash, timeout=tx_timeout_s,
            )
            return {
                "tx_hash": tx_hash.hex(),
                "status": int(receipt.get("status", 0)),
                "block": int(receipt.get("blockNumber", 0)),
            }

    return _RealChainAdapter()


__all__ = [
    "CTF_ADDRESS",
    "PUSD_COLLATERAL",
    "GasTooLowError",
    "build_real_chain_adapter",
    "build_redeemer",
]

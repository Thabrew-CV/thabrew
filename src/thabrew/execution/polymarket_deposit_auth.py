"""ERC-7739 deposit-wallet L1 authentication for Polymarket CLOB V2.

THE FIX for the SDK bug (#70/#76 etc.): `py-clob-client-v2`'s
`create_api_key` signs the ClobAuth L1-auth message with **plain ECDSA** and
sets ``POLY_ADDRESS = EOA``, so the API key binds to the bare EOA and every
deposit-wallet order is rejected ("maker address not allowed" / "signer has
to be the API key address").

The SDK's *order* path (`exchange_order_builder_v2._build_poly_1271_order_signature`)
already wraps orders in the Solady **ERC-7739 `TypedDataSign`** envelope so a
smart-contract deposit wallet can validate them via ERC-1271. This module
applies that **same wrapping to the ClobAuth message**, with
``POLY_ADDRESS = deposit_wallet``, so the API key binds to the deposit
wallet — which is exactly what the CLOB requires (and what the docs at
docs.polymarket.com/trading/deposit-wallets describe).

The deposit wallet is a smart contract (a MetaMask-proxied Safe / an
EIP-7702-delegated EOA) that the operator's EOA key controls; its
`isValidSignature` validates the 7739-wrapped signature. The EOA key signs;
nothing here moves funds.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from eth_abi import encode as abi_encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

_log = logging.getLogger(__name__)

# Matches py_clob_client_v2.signing.eip712 — the ClobAuth L1-auth message.
_CLOB_DOMAIN_NAME = "ClobAuthDomain"
_CLOB_VERSION = "1"
_MSG_TO_SIGN = "This message attests that I control the given wallet"
_CLOBAUTH_TYPE_STRING = (
    "ClobAuth(address address,string timestamp,uint256 nonce,string message)"
)
# ClobAuthDomain has NO verifyingContract (only name/version/chainId).
_DOMAIN_TYPE_STRING_3 = (
    "EIP712Domain(string name,string version,uint256 chainId)"
)
# Solady ERC-7739 TypedDataSign envelope, wrapping a ClobAuth "contents".
_SOLADY_TYPE_STRING = (
    "TypedDataSign(ClobAuth contents,string name,string version,uint256 chainId,"
    "address verifyingContract,bytes32 salt)" + _CLOBAUTH_TYPE_STRING
)

_CLOBAUTH_TYPE_HASH = keccak(text=_CLOBAUTH_TYPE_STRING)
_DOMAIN_TYPE_HASH_3 = keccak(text=_DOMAIN_TYPE_STRING_3)
_SOLADY_TYPE_HASH = keccak(text=_SOLADY_TYPE_STRING)
# Matches the order builder's wrapper domain (Solady defaults for Polymarket).
_DEPOSIT_WALLET_NAME_HASH = keccak(text="DepositWallet")
_DEPOSIT_WALLET_VERSION_HASH = keccak(text="1")
_ZERO_SALT = b"\x00" * 32


def _clob_auth_domain_separator(chain_id: int) -> bytes:
    return keccak(
        primitive=abi_encode(
            ["bytes32", "bytes32", "bytes32", "uint256"],
            [
                _DOMAIN_TYPE_HASH_3,
                keccak(text=_CLOB_DOMAIN_NAME),
                keccak(text=_CLOB_VERSION),
                chain_id,
            ],
        )
    )


def _clob_auth_contents_hash(
    deposit_wallet: str, timestamp: int, nonce: int
) -> bytes:
    """hashStruct(ClobAuth) with address = the deposit wallet."""
    return keccak(
        primitive=abi_encode(
            ["bytes32", "address", "bytes32", "uint256", "bytes32"],
            [
                _CLOBAUTH_TYPE_HASH,
                to_checksum_address(deposit_wallet),
                keccak(text=str(timestamp)),  # timestamp is a string field
                nonce,
                keccak(text=_MSG_TO_SIGN),
            ],
        )
    )


def build_deposit_wallet_l1_headers(
    *,
    eoa_private_key: str,
    deposit_wallet: str,
    chain_id: int,
    timestamp: int | None = None,
    nonce: int = 0,
) -> dict[str, str]:
    """L1 auth headers for the deposit-wallet flow: the ClobAuth message wrapped
    in the ERC-7739 ``TypedDataSign`` envelope (DepositWallet domain), signed by
    the EOA, with ``POLY_ADDRESS = deposit_wallet``. The CLOB validates this via
    the deposit wallet's ``isValidSignature`` (ERC-1271)."""
    ts = timestamp if timestamp is not None else int(time.time())
    deposit_wallet = to_checksum_address(deposit_wallet)

    app_domain_separator = _clob_auth_domain_separator(chain_id)
    contents_hash = _clob_auth_contents_hash(deposit_wallet, ts, nonce)

    typed_data_sign_struct_hash = keccak(
        primitive=abi_encode(
            ["bytes32", "bytes32", "bytes32", "bytes32", "uint256", "address", "bytes32"],
            [
                _SOLADY_TYPE_HASH,
                contents_hash,
                _DEPOSIT_WALLET_NAME_HASH,
                _DEPOSIT_WALLET_VERSION_HASH,
                chain_id,
                deposit_wallet,
                _ZERO_SALT,
            ],
        )
    )
    digest = keccak(
        primitive=b"\x19\x01" + app_domain_separator + typed_data_sign_struct_hash
    )
    signed = Account._sign_hash(digest, private_key=eoa_private_key)
    inner_sig = signed.signature.hex()
    if inner_sig.startswith("0x"):
        inner_sig = inner_sig[2:]

    contents_type_hex = _CLOBAUTH_TYPE_STRING.encode("utf-8").hex()
    contents_type_len = len(_CLOBAUTH_TYPE_STRING).to_bytes(2, "big").hex()
    poly_signature = (
        "0x"
        + inner_sig
        + app_domain_separator.hex()
        + contents_hash.hex()
        + contents_type_hex
        + contents_type_len
    )
    return {
        "POLY_ADDRESS": deposit_wallet,
        "POLY_SIGNATURE": poly_signature,
        "POLY_TIMESTAMP": str(ts),
        "POLY_NONCE": str(nonce),
    }


def create_deposit_wallet_api_creds(
    *,
    host: str,
    chain_id: int,
    eoa_private_key: str,
    deposit_wallet: str,
    nonce: int = 0,
) -> dict[str, Any]:
    """Create (or derive) CLOB API credentials BOUND TO THE DEPOSIT WALLET via
    the ERC-7739 L1 auth. Returns {api_key, api_secret, api_passphrase}.

    Tries POST /auth/api-key first, then GET /auth/derive-api-key (same auth
    headers) — mirroring the SDK's create_or_derive, but with corrected headers.
    Raises on failure with the server's message.
    """
    import httpx

    headers = build_deposit_wallet_l1_headers(
        eoa_private_key=eoa_private_key, deposit_wallet=deposit_wallet,
        chain_id=chain_id, nonce=nonce,
    )
    host = host.rstrip("/")
    last_err: str = ""
    with httpx.Client(timeout=20.0) as c:
        for method, path in (("POST", "/auth/api-key"), ("GET", "/auth/derive-api-key")):
            try:
                resp = c.request(method, f"{host}{path}", headers=headers)
                if resp.status_code == 200:
                    body = resp.json()
                    creds = {
                        "api_key": body.get("apiKey") or body.get("api_key"),
                        "api_secret": body.get("secret") or body.get("api_secret"),
                        "api_passphrase": body.get("passphrase")
                        or body.get("api_passphrase"),
                    }
                    if creds["api_key"]:
                        _log.info(
                            "polymarket_deposit_creds_ok via=%s key=%s…",
                            path, str(creds["api_key"])[:8],
                        )
                        return creds
                last_err = f"{method} {path} -> {resp.status_code} {resp.text[:200]}"
                _log.warning("polymarket_deposit_creds_try_failed %s", last_err)
            except Exception as exc:  # pragma: no cover - network
                last_err = f"{method} {path} -> {exc}"
    raise RuntimeError(f"deposit-wallet api-key creation failed: {last_err}")


__all__ = [
    "build_deposit_wallet_l1_headers",
    "create_deposit_wallet_api_creds",
]

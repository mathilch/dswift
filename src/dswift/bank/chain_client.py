"""A bank's connection to its own CometBFT node: queries and signed tx submission."""
import asyncio
import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

import httpx

from dswift.core.keys import BankKeys
from dswift.core.tx import TxKind, encode_body, encode_tx


def field(obj: object, *path: str) -> object:
    """Walk nested JSON objects; returns None if any step is missing."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = cast(dict[str, object], obj).get(key)
    return obj


class ChainError(Exception):
    """The node returned an error or an unexpected response."""


@dataclass(frozen=True)
class TxResult:
    ok: bool
    code: int | None    # the app's result code (see chain.rules.Code); None if the tx never got a verdict
    height: int | None  # block the tx landed in, if it got that far
    log: str


@dataclass(frozen=True)
class ChainPayment:
    """A private payment's on-chain record, as returned by the /payment/<id> query."""
    sender: str
    receiver: str
    commitment: bytes
    committed_height: int
    status: str  # pending | accepted | rejected | expired | settled


type Cosigner = Callable[[bytes], Awaitable[bytes]]  # body bytes -> the other bank's signature over them


class ChainClient:
    def __init__(self, rpc: str, keys: BankKeys) -> None:
        """One HTTP client to this bank's own node, plus the lock that keeps our nonces in order."""
        self._http = httpx.AsyncClient(base_url=rpc, timeout=30)
        self._keys = keys
        self._lock = asyncio.Lock()  # one submission at a time, so nonces are used in order

    async def aclose(self) -> None:
        """Close the HTTP connection to the node (on shutdown)."""
        await self._http.aclose()

    async def _query(self, path: str) -> object | None:
        """Run an app query; the decoded JSON value, or None if the app says it doesn't exist."""
        resp: object = (await self._http.get("/abci_query", params={"path": f'"{path}"'})).json()
        if field(resp, "error") is not None:
            raise ChainError(f"rpc error: {field(resp, 'error')}")
        value = field(resp, "result", "response", "value")
        if not isinstance(value, str):
            return None  # code != 0: unknown bank / unknown payment
        decoded: object = json.loads(base64.b64decode(value))
        return decoded

    async def bank_info(self, bank_id: str) -> dict[str, object]:
        """Settlement balance, nonce and encryption key of a bank (the app's /bank/<id> query)."""
        info = await self._query(f"/bank/{bank_id}")
        if not isinstance(info, dict):
            raise ChainError(f"unknown bank {bank_id!r}")
        return cast(dict[str, object], info)

    async def enc_pubkey(self, bank_id: str) -> bytes:
        """A bank's X25519 key, from consensus state rather than local config."""
        key = (await self.bank_info(bank_id)).get("enc_pubkey")
        if not isinstance(key, str):
            raise ChainError(f"no encryption key for {bank_id!r}")
        return bytes.fromhex(key)

    async def payment(self, payment_id: bytes) -> ChainPayment | None:
        """A payment's on-chain record, or None if it isn't committed (yet)."""
        info = await self._query(f"/payment/{payment_id.hex()}")
        sender, receiver = field(info, "sender"), field(info, "receiver")
        commitment, height, status = field(info, "commitment"), field(info, "committed_height"), field(info, "status")
        if not (isinstance(sender, str) and isinstance(receiver, str) and isinstance(commitment, str)
                and isinstance(height, int) and isinstance(status, str)):
            return None
        return ChainPayment(sender, receiver, bytes.fromhex(commitment), height, status)

    async def submit(self, kind: TxKind, cosign: Cosigner | None = None) -> TxResult:
        """Sign a tx with this bank's key and wait until it is in a block. With `cosign`, the body
        is first sent for the other bank's signature (Settle), all under the nonce lock.

        Each submission waits for its block (~1 s) before the next starts. Simple and nonce-safe,
        but too slow for load tests; step 8 needs a local nonce counter and broadcast_tx_sync."""
        async with self._lock:
            nonce = (await self.bank_info(self._keys.bank_id))["nonce"]
            if not isinstance(nonce, int):
                raise ChainError("query returned no nonce")
            body = encode_body(self._keys.bank_id, nonce + 1, kind)
            co_signature = await cosign(body) if cosign is not None else b""
            tx = encode_tx(body, self._keys.sign_key.sign(body), co_signature)
            resp: object = (await self._http.get("/broadcast_tx_commit", params={"tx": "0x" + tx.hex()})).json()
        if field(resp, "error") is not None:
            return TxResult(ok=False, code=None, height=None, log=f"rpc error: {field(resp, 'error')}")
        for stage in ("check_tx", "tx_result"):  # mempool admission, then execution in the block
            code = field(resp, "result", stage, "code")
            if code not in (0, None):
                return TxResult(ok=False, code=code if isinstance(code, int) else None, height=None,
                                log=str(field(resp, "result", stage, "log")))
        height = field(resp, "result", "height")
        return TxResult(ok=True, code=0, height=int(height) if isinstance(height, str) else None, log="")

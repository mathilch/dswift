"""A bank's connection to its own CometBFT node: queries and signed tx submission."""
import asyncio
import base64
import json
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
    height: int | None  # block the tx landed in, if it got that far
    log: str


class ChainClient:
    def __init__(self, rpc: str, keys: BankKeys) -> None:
        self._http = httpx.AsyncClient(base_url=rpc, timeout=30)
        self._keys = keys
        self._lock = asyncio.Lock()  # one submission at a time, so nonces are used in order

    async def aclose(self) -> None:
        await self._http.aclose()

    async def bank_info(self, bank_id: str) -> dict[str, object]:
        """Settlement balance and nonce of a bank (the app's /bank/<id> query)."""
        resp: object = (await self._http.get("/abci_query", params={"path": f'"/bank/{bank_id}"'})).json()
        value = field(resp, "result", "response", "value")
        if not isinstance(value, str):
            raise ChainError(f"query failed: {field(resp, 'result', 'response', 'log')}")
        info: object = json.loads(base64.b64decode(value))
        return cast(dict[str, object], info)

    async def submit(self, kind: TxKind) -> TxResult:
        """Sign a tx with this bank's key and wait until it is in a block.

        Each submission waits for its block (~1 s) before the next starts. Simple and nonce-safe,
        but too slow for load tests; step 8 needs a local nonce counter and broadcast_tx_sync."""
        async with self._lock:
            nonce = (await self.bank_info(self._keys.bank_id))["nonce"]
            if not isinstance(nonce, int):
                raise ChainError("query returned no nonce")
            body = encode_body(self._keys.bank_id, nonce + 1, kind)
            tx = encode_tx(body, self._keys.sign_key.sign(body))
            resp: object = (await self._http.get("/broadcast_tx_commit", params={"tx": "0x" + tx.hex()})).json()
        if field(resp, "error") is not None:
            return TxResult(ok=False, height=None, log=f"rpc error: {field(resp, 'error')}")
        for stage in ("check_tx", "tx_result"):  # mempool admission, then execution in the block
            if field(resp, "result", stage, "code") not in (0, None):
                return TxResult(ok=False, height=None, log=str(field(resp, "result", stage, "log")))
        height = field(resp, "result", "height")
        return TxResult(ok=True, height=int(height) if isinstance(height, str) else None, log="")

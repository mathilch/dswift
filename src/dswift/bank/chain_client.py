"""A bank's connection to its own CometBFT node: queries and signed tx submission.

Submission is pipelined: a tx goes to the node's mempool with broadcast_tx_sync (CheckTx only, a few
ms), and a background tracker watches new blocks for it. So a bank can have many txs in flight and
several can share one block, instead of one tx per block.

Nonces come from a local counter, because the chain's committed nonce lags behind the txs still in
the mempool. Txs are broadcast to our own node in nonce order, under a lock. Whenever the counter
might be wrong (a BAD_NONCE, a timeout, a lost connection), it is marked stale; the next submission
waits for every in-flight tx to land or time out, then re-reads the nonce from the chain.
"""
import asyncio
import base64
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

import httpx

from dswift.chain.rules import Code
from dswift.core.keys import BankKeys
from dswift.core.tx import TxKind, encode_body, encode_tx

SUBMIT_TIMEOUT = 30.0  # seconds a tx may take to land in a block before we stop waiting
TRACK_INTERVAL = 0.2   # seconds between checks for new blocks while txs are in flight

log = logging.getLogger("dswift.chain_client")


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
    def __init__(self, rpc: str, keys: BankKeys, *, timeout: float = SUBMIT_TIMEOUT,
                 poll: float = TRACK_INTERVAL, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """One HTTP client to this bank's own node (tests pass a fake `transport`), the nonce
        counter, and the txs we are waiting for, by hash."""
        self._http = httpx.AsyncClient(base_url=rpc, timeout=30, transport=transport)
        self._keys = keys
        self._timeout = timeout
        self._poll = poll
        self._lock = asyncio.Lock()       # nonce assignment + broadcast, so the node sees nonce order
        self._next_nonce = 0
        self._stale = True                # re-read the nonce from the chain before the next tx
        self._in_flight = 0
        self._idle = asyncio.Event()      # set when nothing is in flight
        self._idle.set()
        self._waiters: dict[bytes, asyncio.Future[TxResult]] = {}  # tx hash -> its block result
        self._tracker: asyncio.Task[None] | None = None
        self._scanned = 0                 # the tracker has looked at every block up to here
        self._enc_keys: dict[str, bytes] = {}  # bank ID -> X25519 key (membership is fixed in genesis)

    async def aclose(self) -> None:
        """Stop the block tracker and close the HTTP connection to the node (on shutdown)."""
        if self._tracker is not None:
            self._tracker.cancel()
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
        """A bank's X25519 key, from consensus state rather than local config. Cached: membership
        and keys are fixed in genesis. (With governance or key rotation, the cache would have to
        follow the chain.)"""
        cached = self._enc_keys.get(bank_id)
        if cached is not None:
            return cached
        key = (await self.bank_info(bank_id)).get("enc_pubkey")
        if not isinstance(key, str):
            raise ChainError(f"no encryption key for {bank_id!r}")
        self._enc_keys[bank_id] = bytes.fromhex(key)
        return self._enc_keys[bank_id]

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
        """Sign a tx with this bank's key, put it in our node's mempool, and wait until it is in a
        block. With `cosign`, the body is first sent for the other bank's signature (Settle).

        Result: ok=True, or the app's rejection code (from CheckTx or from the block), or code=None
        when the outcome is unknown (not in a block within the timeout, node unreachable). An
        unknown outcome is not a rejection: the tx may still land later, so callers retry
        idempotently instead of undoing anything.
        """
        async with self._lock:
            if self._stale:
                await self._idle.wait()  # in-flight txs land or time out, so the chain's nonce is final
                nonce = (await self.bank_info(self._keys.bank_id))["nonce"]
                if not isinstance(nonce, int):
                    raise ChainError("query returned no nonce")
                self._next_nonce, self._stale = nonce + 1, False
            nonce = self._next_nonce
            body = encode_body(self._keys.bank_id, nonce, kind)
            co_signature = await cosign(body) if cosign is not None else b""
            tx = encode_tx(body, self._keys.sign_key.sign(body), co_signature)
            tx_hash = hashlib.sha256(tx).digest()  # CometBFT's tx hash
            await self._start_tracker()             # before the broadcast, so no block is missed
            waiter = self._waiters.setdefault(tx_hash, asyncio.get_running_loop().create_future())
            refused = await self._broadcast(tx)
            if refused is not None:  # not in the mempool, so the nonce is still free
                if not waiter.done():
                    self._waiters.pop(tx_hash, None)
                return refused
            self._next_nonce = nonce + 1
            self._in_flight += 1
            self._idle.clear()
        try:
            result = await asyncio.wait_for(asyncio.shield(waiter), self._timeout)
        except TimeoutError:
            self._waiters.pop(tx_hash, None)
            self._mark_stale("a tx was not in a block within the timeout")  # it may have been dropped, leaving a gap in our nonces
            return TxResult(ok=False, code=None, height=None, log=f"not in a block after {self._timeout:.0f} s")
        finally:
            self._in_flight -= 1
            if self._in_flight == 0:
                self._idle.set()
        if result.code == Code.BAD_NONCE:
            self._mark_stale("BAD_NONCE in a block")
        return result

    def _mark_stale(self, reason: str) -> None:
        """The nonce counter may be wrong: the next submission waits for in-flight txs, then
        re-reads the nonce from the chain. Logged, because that wait stalls all our submissions."""
        if not self._stale:
            log.warning("nonce counter stale (%s); resyncing after %d in-flight txs", reason, self._in_flight)
        self._stale = True

    async def _broadcast(self, tx: bytes) -> TxResult | None:
        """Hand the tx to our node's mempool (runs CheckTx only). None if it is in the mempool now;
        otherwise the reason it isn't."""
        try:
            resp: object = (await self._http.get("/broadcast_tx_sync", params={"tx": "0x" + tx.hex()})).json()
        except httpx.HTTPError as e:
            self._mark_stale("node unreachable during broadcast")  # we can't tell whether the node got it
            return TxResult(ok=False, code=None, height=None, log=f"node unreachable: {e}")
        error = field(resp, "error")
        if error is not None:
            if "already exists in cache" in str(field(error, "data")):
                return None  # the same bytes were sent before (a retry): wait for that copy
            return TxResult(ok=False, code=None, height=None, log=f"rpc error: {error}")  # e.g. mempool full
        code = field(resp, "result", "code")
        if code in (0, None):
            return None
        if code == Code.BAD_NONCE:
            self._mark_stale("BAD_NONCE at CheckTx")
        return TxResult(ok=False, code=code if isinstance(code, int) else None, height=None,
                        log=str(field(resp, "result", "log")))

    async def _latest_height(self) -> int:
        resp: object = (await self._http.get("/status")).json()
        height = field(resp, "result", "sync_info", "latest_block_height")
        if not isinstance(height, str):
            raise ChainError(f"no height in status: {field(resp, 'error')}")
        return int(height)

    async def _start_tracker(self) -> None:
        """Start the block tracker on first use, from the current height: a tx broadcast after this
        can only land in a later block."""
        if self._tracker is None or self._tracker.done():
            self._scanned = await self._latest_height()
            self._tracker = asyncio.create_task(self._track())

    async def _track(self) -> None:
        """Forever: look at each new block and resolve the waiters of the txs in it. With nothing
        in flight it just skips ahead (a tx broadcast later can't be in a block we skipped)."""
        while True:
            try:
                latest = await self._latest_height()
                if not self._waiters:
                    self._scanned = max(self._scanned, latest)
                while self._scanned < latest and self._waiters:
                    await self._resolve(self._scanned + 1)
                    self._scanned += 1
            except (httpx.HTTPError, ChainError) as e:
                log.warning("block tracker: node unreachable or incomplete (%s); retrying", e)
            except Exception:
                log.exception("block tracker failed; retrying")  # keep tracking: waiters depend on it
            await asyncio.sleep(self._poll)

    async def _resolve(self, height: int) -> None:
        """Match one block's txs against our waiters and hand each its result."""
        block: object = (await self._http.get("/block", params={"height": height})).json()
        results: object = (await self._http.get("/block_results", params={"height": height})).json()
        if field(block, "result", "block") is None or field(results, "result") is None:
            raise ChainError(f"block {height} unavailable")
        raw_txs = field(block, "result", "block", "data", "txs")
        tx_results = field(results, "result", "txs_results")
        if not isinstance(raw_txs, list) or not isinstance(tx_results, list):
            return  # empty block: both are null
        for raw, res in zip(cast(list[object], raw_txs), cast(list[object], tx_results), strict=True):
            if not isinstance(raw, str):
                continue
            waiter = self._waiters.pop(hashlib.sha256(base64.b64decode(raw)).digest(), None)
            if waiter is None or waiter.done():
                continue
            code = field(res, "code")
            code = code if isinstance(code, int) else 0  # CometBFT's JSON omits a zero code
            waiter.set_result(TxResult(ok=code == 0, code=code, height=height, log=str(field(res, "log") or "")))

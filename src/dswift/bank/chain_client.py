"""A bank's signed submissions to its own CometBFT node.

Submission is pipelined: a tx goes to the node's mempool with broadcast_tx_sync (CheckTx only, a few
ms), and a background tracker watches new blocks for it. So a bank can have many txs in flight and
several can share one block, instead of one tx per block.

Nonces come from a local counter, because the chain's committed nonce lags behind the txs still in
the mempool. Txs are broadcast to our own node in nonce order, under a lock. Whenever the counter
might be wrong (a BAD_NONCE, a timeout, a lost connection), it is marked stale; the next submission
waits for every in-flight tx to land or time out, then re-reads the nonce from the chain.
"""
import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable

from dswift.bank.node import Block, ChainError, NodeClient, TxResult
from dswift.chain.rules import Code
from dswift.chain.state import Payment
from dswift.core.keys import BankKeys
from dswift.core.tx import TxKind, encode_body, encode_tx

SUBMIT_TIMEOUT = 30.0  # seconds a tx may take to land in a block before we stop waiting
TRACK_INTERVAL = 0.2   # seconds between checks for new blocks while txs are in flight

log = logging.getLogger(__name__)

type Cosigner = Callable[[bytes], Awaitable[bytes]]  # body bytes -> the other bank's signature over them


class ChainClient:
    def __init__(self, node: NodeClient, keys: BankKeys, *, timeout: float = SUBMIT_TIMEOUT,
                 poll: float = TRACK_INTERVAL) -> None:
        """This bank's node and keys, the nonce counter, and the txs we are waiting for, by hash."""
        self._node = node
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
        """Stop the block tracker (on shutdown)."""
        if self._tracker is not None:
            self._tracker.cancel()

    async def enc_pubkey(self, bank_id: str) -> bytes:
        """A bank's X25519 key, from consensus state rather than local config. Cached: membership
        and keys are fixed in genesis. (With governance or key rotation, the cache would have to
        follow the chain.)"""
        if bank_id not in self._enc_keys:
            self._enc_keys[bank_id] = (await self._node.bank(bank_id)).enc_pubkey
        return self._enc_keys[bank_id]

    async def payment(self, payment_id: bytes) -> Payment | None:
        """A payment's on-chain record, or None if it isn't committed (yet)."""
        return await self._node.payment(payment_id)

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
                bank = await self._node.bank(self._keys.bank_id)
                self._next_nonce, self._stale = bank.nonce + 1, False
            nonce = self._next_nonce
            body = encode_body(self._keys.bank_id, nonce, kind)
            co_signature = await cosign(body) if cosign is not None else b""
            tx = encode_tx(body, self._keys.sign(body), co_signature)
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
        """Hand the tx to our node's mempool. None if it is in the mempool now; otherwise the reason
        it isn't."""
        try:
            refused = await self._node.broadcast(tx)
        except ChainError as e:
            self._mark_stale("node unreachable during broadcast")  # we can't tell whether the node got it
            return TxResult(ok=False, code=None, height=None, log=f"node unreachable: {e}")
        if refused is not None and refused.code == Code.BAD_NONCE:
            self._mark_stale("BAD_NONCE at CheckTx")
        return refused

    async def _start_tracker(self) -> None:
        """Start the block tracker on first use, from the current height: a tx broadcast after this
        can only land in a later block."""
        if self._tracker is None or self._tracker.done():
            self._scanned = await self._node.latest_height()
            self._tracker = asyncio.create_task(self._track())

    async def _track(self) -> None:
        """Forever: look at each new block and resolve the waiters of the txs in it. With nothing
        in flight it just skips ahead (a tx broadcast later can't be in a block we skipped)."""
        while True:
            try:
                latest = await self._node.latest_height()
                if not self._waiters:
                    self._scanned = max(self._scanned, latest)
                while self._scanned < latest and self._waiters:
                    self._resolve(await self._node.block(self._scanned + 1))
                    self._scanned += 1
            except ChainError as e:
                log.warning("block tracker: %s; retrying", e)
            except Exception:
                log.exception("block tracker failed; retrying")  # keep tracking: waiters depend on it
            await asyncio.sleep(self._poll)

    def _resolve(self, block: Block) -> None:
        """Hand each of our txs in the block its result."""
        for t in block.txs:
            waiter = self._waiters.pop(t.hash, None)
            if waiter is not None and not waiter.done():
                waiter.set_result(TxResult(ok=t.code == 0, code=t.code, height=block.height, log=t.log))

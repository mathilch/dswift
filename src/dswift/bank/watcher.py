"""Follow the chain by polling a node, applying each block exactly once.

Exactly-once: a block's effects and "block h is done" are written in ONE database transaction
(apply_block). A crash before the commit means none of block h was saved, so it is processed again
after restart. A crash after the commit means it is done, so the watcher resumes at h + 1. No effect
can happen twice or be skipped. The handler is synchronous on purpose: no awaits inside the
transaction, so no other coroutine can run in the middle of it, and cancellation can't cut it in half.
"""
import asyncio
import base64
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import cast

import httpx

from dswift.bank.chain_client import ChainError, field
from dswift.bank.store import Store, Tx
from dswift.core.tx import SignedTx, TxDecodeError, decode_tx

POLL_INTERVAL = 0.5  # seconds
log = logging.getLogger("dswift.watcher")


@dataclass(frozen=True)
class PaymentExpired:
    """Block-level event from FinalizeBlock: a PENDING payment passed its deadline."""
    payment_id: bytes


type ChainEvent = PaymentExpired


@dataclass(frozen=True)
class Block:
    height: int
    txs: tuple[SignedTx, ...]         # txs that executed with code 0, in block order
    events: tuple[ChainEvent, ...]    # block-level events, in order


type BlockHandler = Callable[[Tx, Block], None]


class OutOfOrderBlock(Exception):
    """A block was offered that isn't the next one to apply."""


def apply_block(store: Store, block: Block, handle: BlockHandler) -> bool:
    """Apply one block's effects and record its height, atomically.
    Returns False if the block was already applied (a replay is harmless)."""
    with store.transaction() as tx:
        last = tx.last_height()
        if block.height <= last:
            return False
        if block.height != last + 1:
            raise OutOfOrderBlock(f"expected block {last + 1}, got {block.height}")
        handle(tx, block)
        tx.set_last_height(block.height)
    return True


# ---------- reading blocks from the node ----------

async def _latest_height(client: httpx.AsyncClient) -> int:
    """Height of the newest block the node has committed."""
    resp: object = (await client.get("/status")).json()
    height = field(resp, "result", "sync_info", "latest_block_height")
    if not isinstance(height, str):
        raise ChainError(f"bad /status response: {resp}")
    return int(height)  # CometBFT sends heights as strings


def _decode_txs(raw_txs: object, tx_results: object) -> tuple[SignedTx, ...]:
    """The block's txs that succeeded (code 0), decoded. Rejected txs changed nothing on-chain,
    so they are skipped.
    """
    if not isinstance(raw_txs, list) or not isinstance(tx_results, list):
        return ()  # empty block: both are null
    txs: list[SignedTx] = []
    for raw, result in zip(cast(list[object], raw_txs), cast(list[object], tx_results), strict=True):
        if not isinstance(raw, str) or field(result, "code") not in (0, None):
            continue  # rejected txs changed nothing on-chain, so banks ignore them too
        try:
            txs.append(decode_tx(base64.b64decode(raw)))
        except TxDecodeError:
            continue  # a code-0 tx always decodes; this just keeps the watcher alive
    return tuple(txs)


def _decode_events(raw_events: object) -> tuple[ChainEvent, ...]:
    """The block events we care about (payment_expired), decoded."""
    events: list[ChainEvent] = []
    if not isinstance(raw_events, list):
        return ()
    for event in cast(list[object], raw_events):
        if field(event, "type") != "payment_expired":
            continue
        attributes = field(event, "attributes")
        if not isinstance(attributes, list):
            continue
        for attribute in cast(list[object], attributes):
            value = field(attribute, "value")
            if field(attribute, "key") == "payment_id" and isinstance(value, str):
                events.append(PaymentExpired(bytes.fromhex(value)))
    return tuple(events)


async def _fetch_block(client: httpx.AsyncClient, height: int) -> Block:
    """One block's successful txs and events. Raises on any error response: silently treating
    an error as an empty block would mark it processed and lose its effects forever."""
    block: object = (await client.get("/block", params={"height": height})).json()
    results: object = (await client.get("/block_results", params={"height": height})).json()
    if field(block, "result", "block") is None or field(results, "result") is None:
        raise ChainError(f"block {height} unavailable: {field(block, 'error') or field(results, 'error')}")
    return Block(
        height=height,
        txs=_decode_txs(field(block, "result", "block", "data", "txs"),
                        field(results, "result", "txs_results")),
        events=_decode_events(field(results, "result", "finalize_block_events")),
    )


async def follow_chain(rpc: str, store: Store, handle: BlockHandler) -> None:
    """Run forever: resume after the last applied block, apply every new block exactly once.
    Survives node outages. A block whose handler fails is retried, never skipped."""
    async with httpx.AsyncClient(base_url=rpc, timeout=10) as client:
        while True:
            try:
                latest = await _latest_height(client)
                while (next_height := store.last_height() + 1) <= latest:
                    apply_block(store, await _fetch_block(client, next_height), handle)
            except (httpx.HTTPError, ChainError) as e:
                log.warning("node unreachable or incomplete (%s); retrying", e)
            except Exception:
                # A bug in a handler: the block's transaction rolled back. Log loudly, retry later.
                log.exception("failed to apply block %d; will retry", store.last_height() + 1)
            await asyncio.sleep(POLL_INTERVAL)

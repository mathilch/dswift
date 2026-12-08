"""Follow the chain by polling a node, applying each block exactly once.

Exactly-once: a block's effects and "block h is done" are written in ONE database transaction
(apply_block). A crash before the commit means none of block h was saved, so it is processed again
after restart. A crash after the commit means it is done, so the watcher resumes at h + 1. No effect
can happen twice or be skipped. The handler is synchronous on purpose: no awaits inside the
transaction, so no other coroutine can run in the middle of it, and cancellation can't cut it in half.
"""
import asyncio
import logging
from collections.abc import Callable

from dswift.bank.node import Block, ChainError, NodeClient
from dswift.bank.store import Store, Tx

POLL_INTERVAL = 0.5  # seconds
log = logging.getLogger(__name__)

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


async def follow_chain(node: NodeClient, store: Store, handle: BlockHandler) -> None:
    """Run forever: resume after the last applied block, apply every new block exactly once.
    Survives node outages. A block whose handler fails is retried, never skipped."""
    while True:
        try:
            latest = await node.latest_height()
            while (next_height := store.last_height() + 1) <= latest:
                apply_block(store, await node.block(next_height), handle)
        except ChainError as e:
            log.warning("%s; retrying", e)
        except Exception:
            # A bug in a handler: the block's transaction rolled back. Log loudly, retry later.
            log.exception("failed to apply block %d; will retry", store.last_height() + 1)
        await asyncio.sleep(POLL_INTERVAL)

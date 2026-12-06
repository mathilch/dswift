"""Follow the chain by polling a node: hand every successfully executed tx to a callback."""
import asyncio
import base64
import logging
from collections.abc import Awaitable, Callable
from typing import cast

import httpx

from dswift.bank.chain_client import field
from dswift.core.tx import SignedTx, TxDecodeError, decode_tx

POLL_INTERVAL = 0.5  # seconds
log = logging.getLogger("dswift.watcher")


async def _latest_height(client: httpx.AsyncClient) -> int:
    resp: object = (await client.get("/status")).json()
    height = field(resp, "result", "sync_info", "latest_block_height")
    return int(height) if isinstance(height, str) else 0  # CometBFT sends heights as strings


async def _committed_txs(client: httpx.AsyncClient, height: int) -> list[SignedTx]:
    """The txs of one block that executed with code 0, in block order."""
    block: object = (await client.get("/block", params={"height": height})).json()
    results: object = (await client.get("/block_results", params={"height": height})).json()
    raw_txs = field(block, "result", "block", "data", "txs")
    tx_results = field(results, "result", "txs_results")
    if not isinstance(raw_txs, list) or not isinstance(tx_results, list):
        return []  # empty block: both are null
    txs: list[SignedTx] = []
    for raw, result in zip(cast(list[object], raw_txs), cast(list[object], tx_results), strict=True):
        if not isinstance(raw, str) or field(result, "code") not in (0, None):
            continue  # rejected txs changed nothing on-chain, so banks ignore them too
        try:
            txs.append(decode_tx(base64.b64decode(raw)))
        except TxDecodeError:
            continue  # a code-0 tx always decodes; this just keeps the watcher alive
    return txs


async def follow_chain(rpc: str, on_tx: Callable[[SignedTx], Awaitable[None]]) -> None:
    """Run forever. Starts at the current tip (earlier history is ignored) and survives node outages."""
    height: int | None = None
    async with httpx.AsyncClient(base_url=rpc, timeout=10) as client:
        while True:
            try:
                latest = await _latest_height(client)
                if height is None:
                    height = latest
                while height < latest:
                    for tx in await _committed_txs(client, height + 1):
                        await on_tx(tx)
                    height += 1  # only after the whole block was handled
            except httpx.HTTPError as e:
                log.warning("node unreachable (%s); retrying", e)
            await asyncio.sleep(POLL_INTERVAL)

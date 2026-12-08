"""ChainClient's pipelined submission, against a fake CometBFT node (httpx MockTransport):
nonce order, several txs per block, freeing a refused nonce, resync after BAD_NONCE or a timeout,
and waiting for a re-sent tx instead of failing."""
import asyncio
import base64
import json
from collections.abc import Awaitable, Callable

import httpx

from dswift.bank.chain_client import ChainClient
from dswift.bank.node import NodeClient, TxResult
from dswift.chain.rules import Code
from dswift.chain.state import Bank, bank_to_json
from dswift.core import keys
from dswift.core.tx import PublicPayment, decode_tx

A = keys.generate("BANKA")


class FakeNode:
    """Just enough of CometBFT's RPC: a mempool with CheckTx (nonce > committed), a cache of seen
    txs, and blocks made on demand that apply the strict nonce rule (== committed + 1)."""

    def __init__(self) -> None:
        self.height = 1
        self.nonce = 0                       # BANKA's committed nonce
        self.mempool: list[bytes] = []
        self.cache: set[bytes] = set()
        self.blocks: dict[int, list[tuple[bytes, int]]] = {}
        self.broadcast_nonces: list[int] = []  # nonces in the order the node received them
        self.refuse_next: Code | None = None   # CheckTx verdict for the next broadcast

    def make_block(self) -> None:
        self.height += 1
        results: list[tuple[bytes, int]] = []
        for tx in self.mempool:
            nonce = decode_tx(tx).nonce
            code = Code.OK if nonce == self.nonce + 1 else Code.BAD_NONCE
            if code == Code.OK:
                self.nonce = nonce
            results.append((tx, int(code)))
        self.blocks[self.height] = results
        self.mempool.clear()

    def handle(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        match request.url.path:
            case "/abci_query":
                bank = Bank("BANKA", A.sign_pubkey, A.enc_pubkey, balance=0, nonce=self.nonce)
                value = base64.b64encode(json.dumps(bank_to_json(bank)).encode()).decode()
                return httpx.Response(200, json={"result": {"response": {"value": value}}})
            case "/status":
                return httpx.Response(200, json={"result": {"sync_info": {"latest_block_height": str(self.height)}}})
            case "/broadcast_tx_sync":
                tx = bytes.fromhex(params["tx"].removeprefix("0x"))
                if tx in self.cache:
                    return httpx.Response(200, json={"error": {"code": -32603, "data": "tx already exists in cache"}})
                nonce = decode_tx(tx).nonce
                self.broadcast_nonces.append(nonce)
                code = self.refuse_next or (Code.BAD_NONCE if nonce <= self.nonce else Code.OK)
                self.refuse_next = None
                if code != Code.OK:
                    return httpx.Response(200, json={"result": {"code": int(code), "log": code.name}})
                self.cache.add(tx)
                self.mempool.append(tx)
                return httpx.Response(200, json={"result": {"code": 0}})
            case "/block":
                txs = [base64.b64encode(tx).decode() for tx, _ in self.blocks.get(int(params["height"]), [])]
                header = {"time": "2026-12-08T12:00:00.123456789Z"}
                return httpx.Response(200, json={"result": {"block": {"header": header, "data": {"txs": txs or None}}}})
            case "/block_results":
                codes = [{"code": code} for _, code in self.blocks.get(int(params["height"]), [])]
                return httpx.Response(200, json={"result": {"txs_results": codes or None}})
            case path:
                return httpx.Response(404, json={"error": f"unknown path {path}"})


def payment(amount: int) -> PublicPayment:
    return PublicPayment(to_bank="BANKB", amount=amount, debtor_account="", creditor_account="")


def run(test: Callable[[FakeNode, ChainClient], Awaitable[None]], timeout: float = 5.0) -> FakeNode:
    """Run an async test against a fresh node and client."""
    node = FakeNode()

    async def go() -> None:
        async with NodeClient("http://node.test", transport=httpx.MockTransport(node.handle)) as rpc:
            client = ChainClient(rpc, A, timeout=timeout, poll=0.01)
            try:
                await test(node, client)
            finally:
                await client.aclose()
    asyncio.run(go())
    return node


async def until(check: Callable[[], bool]) -> None:
    """Wait (briefly) until the fake node reaches some state."""
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def test_many_txs_in_flight_share_a_block() -> None:
    async def test(node: FakeNode, client: ChainClient) -> None:
        tasks = [asyncio.create_task(client.submit(payment(i + 1))) for i in range(5)]
        await until(lambda: len(node.mempool) == 5)  # all in the mempool before any block
        node.make_block()
        results = await asyncio.gather(*tasks)
        assert all(r.ok and r.height == 2 for r in results), results
    node = run(test)
    assert node.broadcast_nonces == [1, 2, 3, 4, 5]
    assert node.nonce == 5


def test_refused_tx_frees_its_nonce() -> None:
    async def test(node: FakeNode, client: ChainClient) -> None:
        node.refuse_next = Code.INVALID
        refused = await client.submit(payment(1))
        assert not refused.ok and refused.code == Code.INVALID and refused.height is None
        task = asyncio.create_task(client.submit(payment(2)))
        await until(lambda: len(node.mempool) == 1)
        node.make_block()
        assert (await task).ok
    node = run(test)
    assert node.broadcast_nonces == [1, 1]  # the refused tx never entered the mempool


def test_bad_nonce_in_block_resyncs_from_chain() -> None:
    async def test(node: FakeNode, client: ChainClient) -> None:
        task = asyncio.create_task(client.submit(payment(1)))
        await until(lambda: len(node.mempool) == 1)
        node.nonce = 3  # someone else used our key: nonces up to 3 are gone
        node.make_block()
        result = await task
        assert result.code == Code.BAD_NONCE
        task = asyncio.create_task(client.submit(payment(2)))
        await until(lambda: len(node.mempool) == 1)
        node.make_block()
        assert (await task).ok
    node = run(test)
    assert node.broadcast_nonces == [1, 4]  # without the resync the counter would have said 2


def test_timeout_is_unknown_and_a_resend_waits_for_the_first_copy() -> None:
    async def test(node: FakeNode, client: ChainClient) -> None:
        first: TxResult = await client.submit(payment(1))  # no block comes
        assert not first.ok and first.code is None  # unknown, not rejected
        task = asyncio.create_task(client.submit(payment(1)))  # retry: same nonce, same bytes
        await asyncio.sleep(0.05)
        node.make_block()
        assert (await task).ok
    node = run(test, timeout=0.2)
    assert node.broadcast_nonces == [1]  # the retry hit the node's cache and waited for the original
    assert node.nonce == 1

"""NodeClient against canned CometBFT v0.38 responses: blocks with results and events, empty and
incomplete blocks, queries, and broadcast verdicts."""
import asyncio
import base64
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable

import httpx
import pytest

from dswift.bank.node import ChainError, NodeClient
from dswift.chain.rules import Code
from dswift.core import keys
from dswift.core.tx import PaymentCommit, encode_body, encode_tx

A = keys.generate("BANKA")
EXPIRED = uuid.uuid4().bytes


def raw_tx(nonce: int) -> bytes:
    body = encode_body("BANKA", nonce, PaymentCommit(payment_id=uuid.uuid4().bytes, to_bank="BANKB", commitment=bytes(32)))
    return encode_tx(body, A.sign(body))


TXS = (raw_tx(1), raw_tx(2))


def ok(result: object) -> httpx.Response:
    return httpx.Response(200, json={"result": result})


def respond(request: httpx.Request) -> httpx.Response:
    """Shapes as CometBFT sends them: heights as strings, zero codes omitted, null for empty lists."""
    params = request.url.params
    match request.url.path, params.get("height"):
        case "/block", "5":
            return ok({"block": {"header": {"time": "2026-12-08T10:00:00.123456789Z"},
                                 "data": {"txs": [base64.b64encode(tx).decode() for tx in TXS]}}})
        case "/block", _:
            return ok({"block": {"header": {"time": "2026-12-08T10:00:01Z"}, "data": {"txs": None}}})
        case "/block_results", "5":
            return ok({"txs_results": [{"log": ""}, {"code": int(Code.BAD_NONCE), "log": "expected nonce 2"}],
                       "finalize_block_events": [{"type": "payment_expired", "attributes": [
                           {"key": "payment_id", "value": EXPIRED.hex(), "index": True}]}]})
        case "/block_results", "6":
            return ok({"txs_results": None, "finalize_block_events": None})
        case "/block_results", _:  # stored, but not executed yet
            return httpx.Response(200, json={"error": {"code": -32603, "data": "could not find results"}})
        case "/abci_query", _ if params["path"] == '"/bank/BANKA"':
            bank = {"id": "BANKA", "sign_pubkey": A.sign_pubkey.hex(), "enc_pubkey": A.enc_pubkey.hex(),
                    "balance": 10, "nonce": 2}
            return ok({"response": {"value": base64.b64encode(json.dumps(bank).encode()).decode()}})
        case "/abci_query", _:
            return ok({"response": {"code": 1, "log": "not found"}})
        case "/broadcast_tx_sync", _ if params["tx"] == "0x" + TXS[0].hex():
            return httpx.Response(200, json={"error": {"code": -32603, "data": "tx already exists in cache"}})
        case "/broadcast_tx_sync", _:
            return ok({"code": int(Code.BAD_NONCE), "log": "nonce 2 already used"})
        case path, _:
            return httpx.Response(404, json={"error": f"unknown path {path}"})


def run[T](call: Callable[[NodeClient], Awaitable[T]]) -> T:
    async def go() -> T:
        async with NodeClient("http://node.test", transport=httpx.MockTransport(respond)) as node:
            return await call(node)
    return asyncio.run(go())


def test_block_with_results_and_events() -> None:
    block = run(lambda node: node.block(5))
    assert [t.hash for t in block.txs] == [hashlib.sha256(tx).digest() for tx in TXS]
    assert [t.code for t in block.txs] == [0, Code.BAD_NONCE]
    assert [s.nonce for s in block.executed()] == [1]  # the rejected tx changed nothing
    assert block.expired == (EXPIRED,)
    assert block.time == pytest.approx(1796724000.123456789)


def test_empty_block() -> None:
    block = run(lambda node: node.block(6))
    assert block.txs == () and block.expired == ()


def test_block_without_results_yet_is_an_error_not_an_empty_block() -> None:
    with pytest.raises(ChainError):
        run(lambda node: node.block(7))


def test_queries() -> None:
    bank = run(lambda node: node.bank("BANKA"))
    assert (bank.balance, bank.nonce, bank.enc_pubkey) == (10, 2, A.enc_pubkey)
    assert run(lambda node: node.payment(uuid.uuid4().bytes)) is None
    with pytest.raises(ChainError):
        run(lambda node: node.bank("BANKZ"))


def test_broadcast_verdicts() -> None:
    assert run(lambda node: node.broadcast(TXS[0])) is None  # already in the mempool: wait for it
    refused = run(lambda node: node.broadcast(TXS[1]))
    assert refused is not None and refused.code == Code.BAD_NONCE and not refused.ok

"""The wallet: how a block's txs are shown (what every bank can read), and that the page is served."""
import asyncio
import uuid

import httpx

from dswift.bank.node import BlockTx, NodeClient
from dswift.chain.rules import Code
from dswift.core import keys
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    Settle,
    TxKind,
    decode_tx,
    encode_body,
    encode_tx,
)
from dswift.tools.wallet import create_app, tx_view

A = keys.generate("BANKA")
PID = uuid.uuid4().bytes


def block_tx(kind: TxKind, code: int = 0) -> BlockTx:
    body = encode_body("BANKA", 1, kind)
    return BlockTx(b"", decode_tx(encode_tx(body, A.sign(body))), code, "")


def test_a_private_payment_shows_banks_and_hashes_only() -> None:
    view = tx_view(block_tx(PaymentCommit(payment_id=PID, to_bank="BANKB", commitment=bytes(32))))
    assert view == {"ok": True, "signer": "BANKA", "kind": "PaymentCommit", "to_bank": "BANKB",
                    "payment_id": PID.hex(), "commitment": bytes(32).hex()}


def test_settlement_shows_the_net_amount_and_rejections_their_code() -> None:
    settle = tx_view(block_tx(Settle(payer="BANKA", payee="BANKB", amount=25_000, payment_ids=(PID,))))
    assert (settle["amount"], settle["payments"]) == (25_000, 1)
    ack = tx_view(block_tx(PaymentAck(payment_id=PID, accepted=True, reason=""), code=Code.WRONG_STATUS))
    assert (ack["ok"], ack["rejected"]) == (False, "WRONG_STATUS")


def test_page_and_bank_list() -> None:
    app = create_app({"BANKB": "http://b.test", "BANKA": "http://a.test"}, NodeClient("http://observer.test"))

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://wallet.test") as client:
            assert (await client.get("/api/banks")).json() == ["BANKA", "BANKB"]
            assert "What every bank sees" in (await client.get("/")).text
            assert (await client.get("/api/banks/BANKZ/accounts")).status_code == 404
    asyncio.run(go())

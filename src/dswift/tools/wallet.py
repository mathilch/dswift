"""The customer's banking app, for the demo: a web page at http://127.0.0.1:9000 where you open an
account at any bank, send money, follow your payments, check that your balance is counted in your
bank's audited total, and watch what the chain shows every other bank.

  uv run dswift-wallet           (while `uv run dswift-localnet run` is up)

It plays the customer's side. It talks to the banks' APIs like an online-banking app would, but it
checks the balance proof itself, against the root read from the observer node: the bank's word is
never what makes a balance "counted".
"""
import argparse
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from dswift.bank.node import Block, BlockTx, ChainError, NodeClient
from dswift.chain.rules import Code
from dswift.core.directory import load_directory
from dswift.core.jsonpath import JsonError, get, get_list, get_object
from dswift.core.liabilities import ProofError
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    PostAuditRoot,
    PublicPayment,
    Settle,
)
from dswift.tools import localnet
from dswift.tools.cli import check_proof

PORT = 9000
FEED_BLOCKS = 15  # blocks the chain view starts with


class CheckView(BaseModel):
    counted: bool
    reason: str = ""          # why not, when not counted
    balance: int | None = None
    total: int | None = None  # the bank's total liabilities, from the root on-chain
    height: int | None = None  # block the root was posted in


def tx_view(t: BlockTx) -> dict[str, object]:
    """One tx as any member bank can read it from the chain."""
    view: dict[str, object] = {"ok": t.code == 0}
    if t.code != 0:
        try:
            view["rejected"] = Code(t.code).name
        except ValueError:
            view["rejected"] = str(t.code)
    if t.tx is None:
        return view | {"kind": "unreadable"}
    view["signer"] = t.tx.signer
    match t.tx.kind:
        case PublicPayment(to_bank=to_bank, amount=amount, debtor_account=debtor, creditor_account=creditor):
            view |= {"kind": "PublicPayment", "to_bank": to_bank, "amount": amount,
                     "debtor_account": debtor, "creditor_account": creditor}
        case PaymentCommit(payment_id=pid, to_bank=to_bank, commitment=commitment):
            view |= {"kind": "PaymentCommit", "to_bank": to_bank, "payment_id": pid.hex(),
                     "commitment": commitment.hex()}
        case PaymentAck(payment_id=pid, accepted=accepted):
            view |= {"kind": "PaymentAck", "payment_id": pid.hex(), "accepted": accepted}
        case Settle(payer=payer, payee=payee, amount=amount, payment_ids=ids):
            view |= {"kind": "Settle", "payer": payer, "payee": payee, "amount": amount, "payments": len(ids)}
        case PostAuditRoot(root_hash=root_hash, total=total):
            view |= {"kind": "PostAuditRoot", "total": total, "root_hash": root_hash.hex()}
    return view


def block_view(block: Block) -> dict[str, object]:
    return {"height": block.height, "time": block.time, "txs": [tx_view(t) for t in block.txs],
            "expired": [pid.hex() for pid in block.expired]}


def create_app(directory: dict[str, str], observer: NodeClient) -> FastAPI:
    http = httpx.AsyncClient(timeout=30)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        yield
        await http.aclose()
        await observer.aclose()

    app = FastAPI(title="dswift wallet", lifespan=lifespan)

    @app.exception_handler(httpx.HTTPError)
    async def bank_unreachable(_: Request, e: Exception) -> JSONResponse:
        return JSONResponse({"detail": f"the bank didn't answer ({type(e).__name__})"}, status_code=502)

    @app.exception_handler(ChainError)
    async def chain_unreachable(_: Request, e: Exception) -> JSONResponse:
        return JSONResponse({"detail": f"the observer node didn't answer: {e}"}, status_code=503)

    def bank_url(bank: str) -> str:
        if bank not in directory:
            raise HTTPException(status_code=404, detail=f"unknown bank {bank}")
        return directory[bank]

    async def forward(resp: httpx.Response) -> JSONResponse:
        """The bank's answer, as it is."""
        return JSONResponse(resp.json(), status_code=resp.status_code)

    @app.get("/", response_class=HTMLResponse)
    async def page() -> str:
        return Path(__file__).with_name("wallet.html").read_text()

    @app.get("/api/banks")
    async def banks() -> list[str]:
        return sorted(directory)

    @app.get("/api/banks/{bank}/accounts")
    async def accounts(bank: str) -> JSONResponse:
        return await forward(await http.get(f"{bank_url(bank)}/accounts"))

    @app.post("/api/banks/{bank}/accounts")
    async def open_account(bank: str, request: Request) -> JSONResponse:
        body: object = await request.json()
        return await forward(await http.post(f"{bank_url(bank)}/accounts", json=body))

    @app.get("/api/banks/{bank}/accounts/{account}")
    async def account(bank: str, account: str) -> JSONResponse:
        """The account and its private payments, newest first."""
        url = bank_url(bank)
        resp = await http.get(f"{url}/accounts/{account}")
        if resp.status_code != 200:
            return await forward(resp)
        payments = get_list((await http.get(f"{url}/payments")).json())
        mine = [p for p in payments if get(p, "account") == account]
        return JSONResponse({"account": resp.json(), "payments": mine[::-1]})

    @app.post("/api/banks/{bank}/payments")
    async def pay(bank: str, request: Request) -> JSONResponse:
        body: object = await request.json()
        return await forward(await http.post(f"{bank_url(bank)}/payments", json=body))

    @app.post("/api/banks/{bank}/accounts/{account}/check")
    async def check(bank: str, account: str, lie: bool = False) -> CheckView:
        """Is my balance counted in my bank's total? Proof from the bank, root from the observer,
        checked here. With `lie`, act as if the bank's tree held a different balance for me than it
        shows me (to show that this is caught)."""
        resp = await http.get(f"{bank_url(bank)}/proofs/{account}")
        if resp.status_code != 200:
            return CheckView(counted=False, reason=str(get(resp.json(), "detail")))
        audit = await observer.audit(bank)
        if audit is None:
            return CheckView(counted=False, reason=f"{bank} has not posted an audit on-chain")
        try:
            proof: object = get_object(resp.json(), "proof")
            if lie:
                proof = get_object(proof) | {"balance": 1}
            checked = check_proof(proof, account, audit)
        except (ProofError, JsonError) as e:
            return CheckView(counted=False, reason=str(e), total=audit.total, height=audit.height)
        return CheckView(counted=True, balance=checked.balance, total=audit.total, height=audit.height)

    @app.post("/api/banks/{bank}/audits")
    async def audit(bank: str) -> JSONResponse:
        return await forward(await http.post(f"{bank_url(bank)}/audits"))

    @app.post("/api/banks/{bank}/settlements/{counterparty}")
    async def settle(bank: str, counterparty: str) -> JSONResponse:
        return await forward(await http.post(f"{bank_url(bank)}/settlements/{counterparty}"))

    @app.get("/api/chain")
    async def chain(after: int = 0) -> dict[str, object]:
        """Blocks after `after` (the newest FEED_BLOCKS on the first call), oldest first."""
        latest = await observer.latest_height()
        blocks: list[dict[str, object]] = []
        for height in range(max(after + 1, latest - FEED_BLOCKS + 1, 1), latest + 1):
            try:
                blocks.append(block_view(await observer.block(height)))
            except ChainError:
                break  # its results aren't saved yet: next time
        return {"blocks": blocks}

    return app


def main() -> None:
    """Command line entry point (dswift-wallet)."""
    parser = argparse.ArgumentParser(description="the customer's banking app (web page)")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--directory", type=Path, default=localnet.DEFAULT_ROOT / "banks.json", help="bank directory")
    parser.add_argument("--observer", default=localnet.rpc_url(localnet.OBSERVER), help="node to read the chain from")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    port: int = args.port
    directory: Path = args.directory
    observer: str = args.observer
    print(f"wallet: http://127.0.0.1:{port}")
    uvicorn.run(create_app(load_directory(directory), NodeClient(observer)), host="127.0.0.1", port=port,
                log_level="warning")


if __name__ == "__main__":
    main()

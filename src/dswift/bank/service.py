"""A bank's service: customer-facing HTTP API, connected to the bank's own CometBFT node.

  uv run dswift-bank --bank BANKA --port 8000 --rpc http://127.0.0.1:26657
"""
import argparse
import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from dswift.bank.chain_client import ChainClient
from dswift.bank.ledger import Account, Ledger, LedgerError, UnknownAccount
from dswift.bank.watcher import follow_chain
from dswift.core import keys
from dswift.core.keys import BankKeys
from dswift.core.tx import PublicPayment, SignedTx

log = logging.getLogger("dswift.bank")


# ---------- API request/response models (the HTTP edge) ----------

class OpenAccountRequest(BaseModel):
    owner: str
    deposit: int = Field(default=0, ge=0)


class TransferRequest(BaseModel):
    from_account: str
    to_bank: str
    to_account: str
    amount: int = Field(gt=0)


class AccountView(BaseModel):
    account_id: str
    owner: str
    balance: int


class TransferView(BaseModel):
    status: str        # "internal" or "settled on-chain"
    block: int | None  # set for on-chain payments


def _view(account: Account) -> AccountView:
    return AccountView(account_id=account.account_id, owner=account.owner, balance=account.balance)


def _http_error(e: LedgerError) -> HTTPException:
    return HTTPException(status_code=404 if isinstance(e, UnknownAccount) else 400, detail=str(e))


# ---------- the service ----------

def create_app(bank_keys: BankKeys, rpc: str) -> FastAPI:
    bank_id = bank_keys.bank_id
    ledger = Ledger(bank_id)
    chain = ChainClient(rpc, bank_keys)

    async def on_tx(tx: SignedTx) -> None:
        """React to committed txs: credit our customers for public payments addressed to us."""
        match tx.kind:
            case PublicPayment(to_bank=to_bank, amount=amount, creditor_account=creditor) if (
                to_bank == bank_id and creditor
            ):
                try:
                    ledger.credit(creditor, amount)
                    log.info("credited %s with %d from %s", creditor, amount, tx.signer)
                except LedgerError:
                    # The money is in our settlement account but the customer doesn't exist.
                    log.warning("unknown creditor %s: %d from %s held in suspense", creditor, amount, tx.signer)
            case _:
                pass  # not for us, or not a kind we handle yet

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
        watcher = asyncio.create_task(follow_chain(rpc, on_tx))
        yield
        watcher.cancel()
        await chain.aclose()

    app = FastAPI(title=f"dswift bank {bank_id}", lifespan=lifespan)

    @app.post("/accounts")
    def open_account(req: OpenAccountRequest) -> AccountView:
        try:
            return _view(ledger.open(req.owner, req.deposit))
        except LedgerError as e:
            raise _http_error(e) from e

    @app.get("/accounts")
    def list_accounts() -> list[AccountView]:
        return [_view(a) for a in ledger.accounts()]

    @app.get("/accounts/{account_id}")
    def get_account(account_id: str) -> AccountView:
        try:
            return _view(ledger.get(account_id))
        except LedgerError as e:
            raise _http_error(e) from e

    @app.post("/transfers")
    async def transfer(req: TransferRequest) -> TransferView:
        try:
            if req.to_bank == bank_id:
                ledger.transfer(req.from_account, req.to_account, req.amount)
                return TransferView(status="internal", block=None)
            ledger.debit(req.from_account, req.amount)  # take the money first ...
        except LedgerError as e:
            raise _http_error(e) from e
        result = await chain.submit(PublicPayment(
            to_bank=req.to_bank, amount=req.amount,
            debtor_account=req.from_account, creditor_account=req.to_account,
        ))
        if not result.ok:
            ledger.credit(req.from_account, req.amount)  # ... and give it back if the chain refused
            raise HTTPException(status_code=409, detail=f"chain rejected payment: {result.log}")
        return TransferView(status="settled on-chain", block=result.height)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="dswift bank service")
    parser.add_argument("--bank", required=True, help="bank ID, e.g. BANKA")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--rpc", default="http://127.0.0.1:26657", help="this bank's own CometBFT node")
    parser.add_argument("--keys", type=Path, default=Path("localnet/keys"))
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    bank: str = args.bank
    port: int = args.port
    rpc: str = args.rpc
    key_dir: Path = args.keys
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(keys.load(key_dir / f"{bank}.json"), rpc), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()

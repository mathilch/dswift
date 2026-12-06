"""A bank's service: customer-facing HTTP API, connected to the bank's own CometBFT node.

  uv run dswift-bank --bank BANKA --port 8000 --rpc http://127.0.0.1:26657

All endpoints are `async def`, so they run on the event loop's single thread, like the watcher.
That's what makes the one-SQLite-connection, no-locks design safe.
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

from dswift.bank import ledger
from dswift.bank.chain_client import ChainClient
from dswift.bank.ledger import LedgerError, UnknownAccount
from dswift.bank.store import Account, Store, Tx
from dswift.bank.watcher import Block, follow_chain
from dswift.core import keys
from dswift.core.keys import BankKeys
from dswift.core.tx import PublicPayment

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

def create_app(bank_keys: BankKeys, rpc: str, store: Store) -> FastAPI:
    bank_id = bank_keys.bank_id
    chain = ChainClient(rpc, bank_keys)

    def handle_block(tx: Tx, block: Block) -> None:
        """Apply a committed block's effects for this bank. Runs inside the block's DB transaction."""
        for signed in block.txs:
            match signed.kind:
                case PublicPayment(to_bank=to_bank, amount=amount, creditor_account=creditor) if (
                    to_bank == bank_id and creditor
                ):
                    try:
                        ledger.credit(tx, creditor, amount)
                        log.info("block %d: credited %s with %d from %s", block.height, creditor, amount, signed.signer)
                    except LedgerError:
                        # The money is in our settlement account but the customer doesn't exist.
                        log.warning("block %d: unknown creditor %s: %d from %s held in suspense",
                                    block.height, creditor, amount, signed.signer)
                case _:
                    pass  # not for us, or handled in step 5e

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        log.info("resuming after block %d", store.last_height())
        watcher = asyncio.create_task(follow_chain(rpc, store, handle_block))
        yield
        watcher.cancel()
        await chain.aclose()
        store.close()

    app = FastAPI(title=f"dswift bank {bank_id}", lifespan=lifespan)

    @app.post("/accounts")
    async def open_account(req: OpenAccountRequest) -> AccountView:
        try:
            with store.transaction() as tx:
                return _view(ledger.open_account(tx, bank_id, req.owner, req.deposit))
        except LedgerError as e:
            raise _http_error(e) from e

    @app.get("/accounts")
    async def list_accounts() -> list[AccountView]:
        with store.transaction() as tx:
            return [_view(a) for a in ledger.accounts(tx)]

    @app.get("/accounts/{account_id}")
    async def get_account(account_id: str) -> AccountView:
        try:
            with store.transaction() as tx:
                return _view(ledger.get(tx, account_id))
        except LedgerError as e:
            raise _http_error(e) from e

    @app.post("/transfers")
    async def transfer(req: TransferRequest) -> TransferView:
        try:
            with store.transaction() as tx:
                if req.to_bank == bank_id:
                    ledger.transfer(tx, req.from_account, req.to_account, req.amount)
                    return TransferView(status="internal", block=None)
                ledger.debit(tx, req.from_account, req.amount)  # take the money first (committed) ...
        except LedgerError as e:
            raise _http_error(e) from e
        # Known gap for public payments: a crash right here loses the debit. Private payments (5e)
        # close it with a stored payment record that is re-submitted after a restart.
        result = await chain.submit(PublicPayment(
            to_bank=req.to_bank, amount=req.amount,
            debtor_account=req.from_account, creditor_account=req.to_account,
        ))
        if not result.ok:
            with store.transaction() as tx:
                ledger.credit(tx, req.from_account, req.amount)  # ... and give it back if the chain refused
            raise HTTPException(status_code=409, detail=f"chain rejected payment: {result.log}")
        return TransferView(status="settled on-chain", block=result.height)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="dswift bank service")
    parser.add_argument("--bank", required=True, help="bank ID, e.g. BANKA")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--rpc", default="http://127.0.0.1:26657", help="this bank's own CometBFT node")
    parser.add_argument("--keys", type=Path, default=Path("localnet/keys"))
    parser.add_argument("--db", type=Path, help="SQLite file (default: localnet/banks/<bank>.sqlite)")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    bank: str = args.bank
    port: int = args.port
    rpc: str = args.rpc
    key_dir: Path = args.keys
    db_arg: Path | None = args.db
    db = db_arg if db_arg is not None else Path("localnet/banks") / f"{bank}.sqlite"
    logging.basicConfig(level=logging.INFO)
    app = create_app(keys.load(key_dir / f"{bank}.json"), rpc, Store(db))
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()

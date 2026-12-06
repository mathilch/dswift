"""A bank's service: customer-facing HTTP API plus the bank-to-bank endpoints, connected to the
bank's own CometBFT node.

  uv run dswift-bank --bank BANKA --port 8000 --rpc http://127.0.0.1:26657

All endpoints are `async def`, so they run on the event loop's single thread, like the watcher and
the reconcile loop. That's what makes the one-SQLite-connection, no-locks design safe.
"""
import argparse
import asyncio
import base64
import binascii
import json
import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from dswift.bank import ledger
from dswift.bank.audit import AuditError, Auditor
from dswift.bank.chain_client import ChainClient, ChainError
from dswift.bank.ledger import LedgerError, UnknownAccount
from dswift.bank.payments import NotYetCommitted, PaymentEngine, PaymentError, uetr_str
from dswift.bank.store import Account, Store, StoredPayment
from dswift.bank.watcher import follow_chain
from dswift.core import keys
from dswift.core.crypto import DecryptionError
from dswift.core.keys import BankKeys
from dswift.core.liabilities import proof_to_json
from dswift.core.pacs008 import Pacs008Error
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


class PaymentRequest(BaseModel):
    from_account: str
    to_bank: str
    to_account: str
    creditor_name: str
    amount: int = Field(gt=0)
    reference: str = "NOTPROVIDED"  # the customer's end-to-end reference (ISO's default when absent)
    remittance_info: str = ""


class PayloadDelivery(BaseModel):  # bank to bank
    sender: str
    payment_id: str  # UETR
    sealed: str      # base64


class CosignRequest(BaseModel):    # bank to bank
    body: str        # hex of the TxBody bytes to co-sign


class AccountView(BaseModel):
    account_id: str
    owner: str
    balance: int


class TransferView(BaseModel):
    status: str        # "internal" or "settled on-chain"
    block: int | None  # set for on-chain payments


class PaymentView(BaseModel):
    payment_id: str    # UETR
    direction: str
    counterparty: str
    account: str
    amount: int
    status: str


class CosignView(BaseModel):
    co_signature: str  # hex


class AuditView(BaseModel):
    height: int | None  # block the root was posted in
    accounts: int
    total: int


class SettlementView(BaseModel):
    payer: str
    payee: str
    amount: int
    payments: int
    block: int | None


def _account_view(account: Account) -> AccountView:
    """Account -> its JSON shape."""
    return AccountView(account_id=account.account_id, owner=account.owner, balance=account.balance)


def _payment_view(p: StoredPayment) -> PaymentView:
    """Stored payment -> its JSON shape (ID as UETR text)."""
    return PaymentView(payment_id=uetr_str(p.payment_id), direction=p.direction.value, counterparty=p.counterparty,
                       account=p.local_account, amount=p.amount, status=p.status.value)


def _http_error(e: Exception) -> HTTPException:
    """Map domain errors to HTTP status codes."""
    match e:
        case UnknownAccount():
            return HTTPException(status_code=404, detail=str(e))
        case NotYetCommitted():
            return HTTPException(status_code=409, detail=str(e))  # sender retries
        case ChainError():
            return HTTPException(status_code=503, detail=str(e))
        case _:
            return HTTPException(status_code=400, detail=str(e))


_DOMAIN_ERRORS = (LedgerError, PaymentError, DecryptionError, Pacs008Error, ChainError)


def _payment_id(uetr: str) -> bytes:
    """UETR text from a URL or request -> the 16 bytes used internally (400 if not a UUID)."""
    try:
        return uuid.UUID(uetr).bytes
    except ValueError as e:
        raise HTTPException(status_code=400, detail="payment_id must be a UUID") from e


# ---------- the service ----------

def create_app(bank_keys: BankKeys, rpc: str, store: Store, directory: dict[str, str]) -> FastAPI:
    """Build the bank's web app. Three things run in it, all on one thread:
      1. the HTTP endpoints below (for customers, and for other banks)
      2. the watcher: applies every committed block exactly once (engine.handle_block)
      3. the reconcile loop: retries unfinished steps (engine.run)

    A private payment from here: POST /payments -> engine.send -> commitment on-chain and payload
    to the receiver's POST /payloads -> receiver answers on-chain -> both watchers update their books.
    """
    bank_id = bank_keys.bank_id
    chain = ChainClient(rpc, bank_keys)
    engine = PaymentEngine(bank_keys, store, chain, directory)
    auditor = Auditor(bank_id, store, chain)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
        """Start the watcher and the reconcile loop with the app; on shutdown, stop them and close
        all connections.
        """
        log.info("resuming after block %d", store.last_height())
        tasks = [asyncio.create_task(follow_chain(rpc, store, engine.handle_block)),
                 asyncio.create_task(engine.run()),
                 asyncio.create_task(auditor.run())]
        yield
        for task in tasks:
            task.cancel()
        await engine.aclose()
        await chain.aclose()
        store.close()

    app = FastAPI(title=f"dswift bank {bank_id}", lifespan=lifespan)

    # --- customer accounts ---

    @app.post("/accounts")
    async def open_account(req: OpenAccountRequest) -> AccountView:
        """Open a customer account with an optional cash deposit."""
        try:
            with store.transaction() as tx:
                return _account_view(ledger.open_account(tx, bank_id, req.owner, req.deposit))
        except LedgerError as e:
            raise _http_error(e) from e

    @app.get("/accounts")
    async def list_accounts() -> list[AccountView]:
        """All customer accounts of this bank."""
        with store.transaction() as tx:
            return [_account_view(a) for a in ledger.accounts(tx)]

    @app.get("/accounts/{account_id}")
    async def get_account(account_id: str) -> AccountView:
        """One customer account and its balance."""
        try:
            with store.transaction() as tx:
                return _account_view(ledger.get(tx, account_id))
        except LedgerError as e:
            raise _http_error(e) from e

    # --- public payments (level 1) ---

    @app.post("/transfers")
    async def transfer(req: TransferRequest) -> TransferView:
        """Public payment (level 1), or an internal transfer if both accounts are ours.
        Flow: debit the customer -> PublicPayment on-chain -> refund if the chain refuses.
        The receiving bank credits its customer when its watcher sees the tx in a block.
        """
        try:
            with store.transaction() as tx:
                if req.to_bank == bank_id:
                    ledger.transfer(tx, req.from_account, req.to_account, req.amount)
                    return TransferView(status="internal", block=None)
                ledger.debit(tx, req.from_account, req.amount)  # take the money first (committed) ...
        except LedgerError as e:
            raise _http_error(e) from e
        # Known gap for public payments: a crash right here loses the debit. Private payments close
        # it with a stored payment record that the reconcile loop re-submits.
        result = await chain.submit(PublicPayment(
            to_bank=req.to_bank, amount=req.amount,
            debtor_account=req.from_account, creditor_account=req.to_account,
        ))
        if result.code is None:  # outcome unknown: it may still land, so refunding could pay twice
            raise HTTPException(status_code=503, detail=f"payment submitted, outcome unknown: {result.log}")
        if not result.ok:
            with store.transaction() as tx:
                ledger.credit(tx, req.from_account, req.amount)  # ... and give it back if the chain refused
            raise HTTPException(status_code=409, detail=f"chain rejected payment: {result.log}")
        return TransferView(status="settled on-chain", block=result.height)

    # --- private payments (level 2) ---

    @app.post("/payments")
    async def send_payment(req: PaymentRequest) -> PaymentView:
        """Private payment (level 2). Debits the customer now; the rest happens in the background
        (commitment on-chain, payload delivery, the receiver's answer). Poll GET /payments/{id}.
        """
        try:
            pid = await engine.send(req.from_account, req.to_bank, req.to_account, req.creditor_name,
                                    req.amount, req.reference, req.remittance_info)
        except _DOMAIN_ERRORS as e:
            raise _http_error(e) from e
        with store.transaction() as tx:
            stored = tx.get_payment(pid)
        if stored is None:  # can't happen: engine.send just wrote it
            raise HTTPException(status_code=500, detail="payment vanished after creation")
        return _payment_view(stored)

    @app.get("/payments")
    async def list_payments() -> list[PaymentView]:
        """All private payments this bank sent or received, with their status."""
        with store.transaction() as tx:
            return [_payment_view(p) for p in tx.payments()]

    @app.get("/payments/{uetr}")
    async def get_payment(uetr: str) -> PaymentView:
        """One private payment's status, by UETR."""
        with store.transaction() as tx:
            p = tx.get_payment(_payment_id(uetr))
        if p is None:
            raise HTTPException(status_code=404, detail="unknown payment")
        return _payment_view(p)

    # --- proof of liabilities ---

    @app.post("/audits")
    async def run_audit() -> AuditView:
        """Run an audit now: commit to all balances and post the root on-chain (normally automatic)."""
        try:
            posted = await auditor.run_audit()
        except AuditError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        return AuditView(height=posted.height, accounts=posted.accounts, total=posted.audit.root.total)

    @app.get("/proofs/{account_id}")
    async def get_proof(account_id: str) -> dict[str, object]:
        """A customer's inclusion proof. Verify it against the root on-chain, read from a node this
        bank doesn't control: `dswift verify <account>`."""
        try:
            posted, proof = auditor.proof(account_id)
        except AuditError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return {"bank_id": bank_id, "audit_height": posted.height, "proof": proof_to_json(proof)}

    # --- bank to bank ---

    @app.post("/payloads")
    async def receive_payload(req: PayloadDelivery) -> dict[str, str]:
        """Bank to bank: another bank delivers the encrypted payload of one of its payments to us.
        200 = stored (verified against the chain), 409 = commitment not on-chain yet (retry later),
        400 = invalid. The sender's outbox keeps retrying until it gets a 200.
        """
        try:
            sealed = base64.b64decode(req.sealed, validate=True)
        except binascii.Error as e:
            raise HTTPException(status_code=400, detail="sealed must be base64") from e
        try:
            await engine.receive(req.sender, _payment_id(req.payment_id), sealed)
        except _DOMAIN_ERRORS as e:
            raise _http_error(e) from e
        return {"status": "received"}

    @app.post("/settlements/cosign")
    async def cosign(req: CosignRequest) -> CosignView:
        """Bank to bank: the payer asks us to co-sign a settlement. We sign only if it matches our
        own records.
        """
        try:
            return CosignView(co_signature=engine.cosign(bytes.fromhex(req.body)).hex())
        except ValueError as e:  # bad hex
            raise HTTPException(status_code=400, detail="body must be hex") from e
        except _DOMAIN_ERRORS as e:
            raise _http_error(e) from e

    # Registered after /settlements/cosign on purpose: routes match in registration order.
    @app.post("/settlements/{counterparty}")
    async def settle(counterparty: str, delegated: bool = False) -> SettlementView:
        """Settle everything accepted with `counterparty` as one net transfer. If they owe us, the
        request is passed on to them, because the payer signs. `delegated` marks a passed-on request.
        """
        try:
            r = await engine.settle(counterparty, delegated=delegated)
        except _DOMAIN_ERRORS as e:
            raise _http_error(e) from e
        return SettlementView(payer=r.payer, payee=r.payee, amount=r.amount, payments=r.payments, block=r.height)

    return app


class DirectoryError(Exception):
    """The bank directory file is missing entries or malformed."""


def load_directory(path: Path) -> dict[str, str]:
    """Bank ID -> service URL, from the JSON file written by dswift-localnet."""
    raw: object = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise DirectoryError(f"{path}: expected a JSON object")
    entries = cast(dict[object, object], raw)
    directory: dict[str, str] = {}
    for bank, url in entries.items():
        if not isinstance(bank, str) or not isinstance(url, str):
            raise DirectoryError(f"{path}: expected bank ID -> URL strings")
        directory[bank] = url
    return directory


def main() -> None:
    """Command line entry point (dswift-bank): load keys, database and bank directory, then serve."""
    parser = argparse.ArgumentParser(description="dswift bank service")
    parser.add_argument("--bank", required=True, help="bank ID, e.g. BANKA")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--rpc", default="http://127.0.0.1:26657", help="this bank's own CometBFT node")
    parser.add_argument("--keys", type=Path, default=Path("localnet/keys"))
    parser.add_argument("--db", type=Path, help="SQLite file (default: localnet/banks/<bank>.sqlite)")
    parser.add_argument("--directory", type=Path, default=Path("localnet/banks.json"), help="bank ID -> URL")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    bank: str = args.bank
    port: int = args.port
    rpc: str = args.rpc
    key_dir: Path = args.keys
    db_arg: Path | None = args.db
    directory_path: Path = args.directory
    db = db_arg if db_arg is not None else Path("localnet/banks") / f"{bank}.sqlite"
    logging.basicConfig(level=logging.INFO)
    app = create_app(keys.load(key_dir / f"{bank}.json"), rpc, Store(db), load_directory(directory_path))
    uvicorn.run(app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()

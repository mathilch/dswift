"""dswift command-line client.

  dswift balance BANKA                 settlement balance and nonce of a bank
  dswift pay BANKA BANKB 500           public payment between two banks' settlement accounts (admin)
  dswift verify BANKB-0001             customer check: is my balance in my bank's audited total?
  dswift verify BANKB-0001 --save p.json      ... and keep the proof the bank gave
  dswift verify BANKB-0001 --proof p.json     check a saved proof instead of asking the bank

Defaults point at the local network (dswift-localnet).
"""
import argparse
import asyncio
import json
from pathlib import Path

import httpx

from dswift.bank.chain_client import ChainClient
from dswift.bank.node import ChainError, NodeClient
from dswift.chain.state import AuditRoot
from dswift.core import curve, keys
from dswift.core.directory import load_directory
from dswift.core.jsonpath import JsonError, get, load_file
from dswift.core.liabilities import (
    InclusionProof,
    ProofError,
    PublishedRoot,
    proof_from_json,
)
from dswift.core.liabilities import verify as verify_proof
from dswift.core.tx import PublicPayment
from dswift.tools import localnet


def _euros(minor: int) -> str:
    """2500 -> 'EUR 25.00'."""
    return f"EUR {minor // 100:,}.{minor % 100:02d}"


async def balance(rpc: str, bank_id: str) -> None:
    """Print a bank's settlement balance and nonce, from chain state."""
    async with NodeClient(rpc) as node:
        bank = await node.bank(bank_id)
    print(f"{bank.bank_id}: {_euros(bank.balance)}, nonce {bank.nonce}")


async def pay(rpc: str, key_dir: Path, sender: str, receiver: str, amount: int) -> None:
    """Sign a PublicPayment with the sender's key and wait until it is in a block. It uses the
    sender's nonces: if that bank's service is submitting at the same time, one of them gets a
    BAD_NONCE, resyncs and retries."""
    async with NodeClient(rpc) as node:
        chain = ChainClient(node, keys.load(key_dir / f"{sender}.json"))
        try:
            result = await chain.submit(PublicPayment(to_bank=receiver, amount=amount))
        finally:
            await chain.aclose()
    if not result.ok:
        raise SystemExit(f"payment failed (code {result.code}): {result.log}")
    print(f"paid {_euros(amount)}: {sender} -> {receiver}, block {result.height}")


def check_proof(data: object, account_id: str, audit: AuditRoot) -> InclusionProof:
    """Is `data` (a proof as JSON) a valid proof that `account_id` is in the tree under this
    on-chain root? Returns the proof; raises ProofError saying why not."""
    proof = proof_from_json(data)
    if proof.account_id != account_id:  # a valid proof, but for someone else's account
        raise ProofError(f"the proof is for {proof.account_id}, not {account_id}")
    try:
        blinding = curve.scalar_from_bytes(audit.blinding)
    except ValueError as e:
        raise ProofError("the on-chain root's blinding isn't a valid scalar") from e
    verify_proof(proof, PublishedRoot(audit.root_hash, audit.commitment, audit.total, blinding))
    return proof


async def _fetch_proof(directory: Path, bank_id: str, account_id: str) -> object:
    """The inclusion proof the customer's own bank gives for this account (JSON)."""
    url = load_directory(directory).get(bank_id)
    if url is None:
        raise SystemExit(f"{bank_id} is not in {directory}")
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.get(f"{url}/proofs/{account_id}")
    if resp.status_code != 200:
        raise SystemExit(f"{bank_id} gave no proof: {resp.text}")
    return get(resp.json(), "proof")


async def verify(observer: str, directory: Path, account_id: str, save: Path | None, saved: Path | None) -> None:
    """The customer's check. The proof comes from the customer's own bank (or a file, `saved`), but
    the root comes from a node the bank doesn't control, so the bank can't show this customer a
    private, smaller tree. Only the latest root is in chain state, so a saved proof verifies only
    until the bank's next audit (every 60 s)."""
    bank_id = account_id.split("-", 1)[0]  # BANKB-0001 -> BANKB
    data = load_file(saved) if saved is not None else await _fetch_proof(directory, bank_id, account_id)
    if save is not None:
        save.write_text(json.dumps(data, indent=2) + "\n")
    async with NodeClient(observer) as node:
        audit = await node.audit(bank_id)
    if audit is None:
        raise SystemExit(f"NOT VERIFIED: {bank_id} has no audit root on-chain")
    try:
        proof = check_proof(data, account_id, audit)
    except ProofError as e:
        raise SystemExit(f"NOT VERIFIED: {e}") from e
    print(f"verified: {account_id} with {_euros(proof.balance)} is counted in {bank_id}'s total liabilities "
          f"of {_euros(audit.total)} (audit root from block {audit.height}, read from {observer})")


def main() -> None:
    """Command line entry point (dswift): `balance`, `pay` or `verify`."""
    parser = argparse.ArgumentParser(description="dswift client")
    parser.add_argument("--rpc", default=localnet.rpc_url(0), help="CometBFT RPC address")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("balance", help="settlement balance and nonce of a bank")
    b.add_argument("bank")
    p = sub.add_parser("pay", help="public payment between two banks' settlement accounts")
    p.add_argument("sender")
    p.add_argument("receiver")
    p.add_argument("amount", type=int, help="minor units (cents)")
    p.add_argument("--keys", type=Path, default=localnet.DEFAULT_ROOT / "keys", help="directory with bank key files")
    v = sub.add_parser("verify", help="check that your balance is in your bank's audited total")
    v.add_argument("account", help="your account ID, e.g. BANKB-0001")
    v.add_argument("--observer", default=localnet.rpc_url(localnet.OBSERVER), help="node to read the audit root from")
    v.add_argument("--directory", type=Path, default=localnet.DEFAULT_ROOT / "banks.json", help="bank directory")
    v.add_argument("--save", type=Path, help="also write the bank's proof to this file")
    v.add_argument("--proof", type=Path, help="check this saved proof instead of asking the bank")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    command: str = args.command
    rpc: str = args.rpc
    try:
        match command:
            case "balance":
                bank: str = args.bank
                asyncio.run(balance(rpc, bank))
            case "pay":
                key_dir: Path = args.keys
                sender: str = args.sender
                receiver: str = args.receiver
                amount: int = args.amount
                asyncio.run(pay(rpc, key_dir, sender, receiver, amount))
            case _:
                account: str = args.account
                observer: str = args.observer
                directory: Path = args.directory
                save: Path | None = args.save
                saved: Path | None = args.proof
                asyncio.run(verify(observer, directory, account, save, saved))
    except (ChainError, JsonError, OSError, httpx.HTTPError) as e:  # unreachable node or bank, bad files
        raise SystemExit(f"error: {e}") from e


if __name__ == "__main__":
    main()

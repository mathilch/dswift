"""dswift command-line client.

  dswift balance BANKA                 settlement balance and nonce of a bank
  dswift pay BANKA BANKB 500           public payment between two banks' settlement accounts (admin)
  dswift verify BANKB-0001             customer check: is my balance in my bank's audited total?

Defaults point at the local network (dswift-localnet).
"""
import argparse
import asyncio
from pathlib import Path

import httpx

from dswift.bank.chain_client import ChainClient
from dswift.bank.node import ChainError, NodeClient
from dswift.core import curve, keys
from dswift.core.directory import load_directory
from dswift.core.jsonpath import JsonError, get
from dswift.core.liabilities import ProofError, PublishedRoot, proof_from_json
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


async def verify(observer: str, directory: Path, account_id: str) -> None:
    """The customer's check. The proof comes from the customer's own bank, but the root comes from a
    node the bank doesn't control, so the bank can't show this customer a private, smaller tree."""
    bank_id = account_id.split("-", 1)[0]  # BANKB-0001 -> BANKB
    url = load_directory(directory).get(bank_id)
    if url is None:
        raise SystemExit(f"{bank_id} is not in {directory}")
    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.get(f"{url}/proofs/{account_id}")
    if resp.status_code != 200:
        raise SystemExit(f"{bank_id} gave no proof: {resp.text}")
    async with NodeClient(observer) as node:
        audit = await node.audit(bank_id)
    if audit is None:
        raise SystemExit(f"NOT VERIFIED: {bank_id} has no audit root on-chain")
    try:
        proof = proof_from_json(get(resp.json(), "proof"))
        verify_proof(proof, PublishedRoot(audit.root_hash, audit.commitment, audit.total,
                                          curve.scalar_from_bytes(audit.blinding)))
    except (ProofError, ValueError) as e:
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
                asyncio.run(verify(observer, directory, account))
    except (ChainError, JsonError, OSError, httpx.HTTPError) as e:  # unreachable node or bank, bad files
        raise SystemExit(f"error: {e}") from e


if __name__ == "__main__":
    main()

"""dswift command-line client.

  dswift balance BANKA                 settlement balance of a bank
  dswift pay BANKA BANKB 500           public payment between two banks (admin)
  dswift verify BANKB-0001             customer check: is my balance in my bank's audited total?
"""
import argparse
import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import cast

from dswift.core import curve, keys
from dswift.core.liabilities import ProofError, PublishedRoot, proof_from_json
from dswift.core.liabilities import verify as verify_proof
from dswift.core.tx import PublicPayment, encode_body, encode_tx

DEFAULT_RPC = "http://127.0.0.1:26657"
OBSERVER_RPC = "http://127.0.0.1:26697"  # the regulator's node: no bank controls it


def _rpc(rpc: str, method: str, params: dict[str, str]) -> object:
    """Call a CometBFT RPC endpoint (URI style) and return the parsed JSON."""
    url = f"{rpc}/{method}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as resp:
        body: object = json.loads(resp.read())
    return body


def _field(obj: object, *path: str) -> object:
    """Walk nested JSON objects; returns None if any step is missing."""
    for key in path:
        if not isinstance(obj, dict):
            return None
        obj = cast(dict[str, object], obj).get(key)
    return obj


def bank_info(rpc: str, bank_id: str) -> dict[str, object]:
    """Settlement balance and nonce of a bank, from the app's /bank/<id> query."""
    resp = _rpc(rpc, "abci_query", {"path": f'"/bank/{bank_id}"'})
    value = _field(resp, "result", "response", "value")
    if not isinstance(value, str):
        raise SystemExit(f"query failed: {_field(resp, 'result', 'response', 'log')}")
    info: object = json.loads(base64.b64decode(value))
    return cast(dict[str, object], info)


def pay(rpc: str, key_dir: Path, sender: str, receiver: str, amount: int) -> None:
    """Sign a PublicPayment with the sender's key and wait until it is in a block."""
    bank_keys = keys.load(key_dir / f"{sender}.json")
    nonce = bank_info(rpc, sender)["nonce"]
    if not isinstance(nonce, int):
        raise SystemExit("query returned no nonce")
    body = encode_body(sender, nonce + 1, PublicPayment(to_bank=receiver, amount=amount))
    tx = encode_tx(body, bank_keys.sign_key.sign(body))
    resp = _rpc(rpc, "broadcast_tx_commit", {"tx": "0x" + tx.hex()})
    if _field(resp, "error") is not None:
        raise SystemExit(f"rpc error: {_field(resp, 'error')}")
    # Two verdicts: CheckTx (mempool admission), then the result inside the block.
    for stage in ("check_tx", "tx_result"):
        code = _field(resp, "result", stage, "code")
        if code != 0:
            raise SystemExit(f"{stage} rejected (code {code}): {_field(resp, 'result', stage, 'log')}")
    print(f"paid {amount}: {sender} -> {receiver}, block {_field(resp, 'result', 'height')}")


def _euros(minor: int) -> str:
    """2500 -> 'EUR 25.00'."""
    return f"EUR {minor // 100:,}.{minor % 100:02d}"


def _bank_url(directory: Path, bank_id: str) -> str:
    """A bank's service URL from the bank directory written by dswift-localnet."""
    data: object = json.loads(directory.read_text())
    url = _field(data, bank_id)
    if not isinstance(url, str):
        raise SystemExit(f"{bank_id} is not in {directory}")
    return url


def verify(observer: str, directory: Path, account_id: str) -> None:
    """The customer's check. The proof comes from the customer's own bank, but the root comes from a
    node the bank doesn't control, so the bank can't show this customer a private, smaller tree."""
    bank_id = account_id.split("-", 1)[0]  # BANKB-0001 -> BANKB
    try:
        with urllib.request.urlopen(f"{_bank_url(directory, bank_id)}/proofs/{account_id}", timeout=30) as resp:
            data: object = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{bank_id} gave no proof: {e.read().decode()}") from e
    try:
        proof = proof_from_json(_field(data, "proof"))
    except ProofError as e:
        raise SystemExit(f"NOT VERIFIED: {e}") from e

    resp_root = _rpc(observer, "abci_query", {"path": f'"/audit/{bank_id}"'})
    value = _field(resp_root, "result", "response", "value")
    if not isinstance(value, str):
        raise SystemExit(f"NOT VERIFIED: {bank_id} has no audit root on-chain")
    on_chain: object = json.loads(base64.b64decode(value))
    root_hash, commitment = _field(on_chain, "root_hash"), _field(on_chain, "commitment")
    total, blinding, height = _field(on_chain, "total"), _field(on_chain, "blinding"), _field(on_chain, "height")
    if not (isinstance(root_hash, str) and isinstance(commitment, str) and isinstance(total, int)
            and isinstance(blinding, str)):
        raise SystemExit("NOT VERIFIED: unexpected audit root from the chain")
    root = PublishedRoot(bytes.fromhex(root_hash), bytes.fromhex(commitment), total,
                         curve.scalar_from_bytes(bytes.fromhex(blinding)))
    try:
        verify_proof(proof, root)
    except ProofError as e:
        raise SystemExit(f"NOT VERIFIED: {e}") from e
    print(f"verified: {account_id} with {_euros(proof.balance)} is counted in {bank_id}'s total liabilities "
          f"of {_euros(total)} (audit root from block {height}, read from {observer})")


def main() -> None:
    """Command line entry point (dswift): `pay`, `balance` or `verify`."""
    parser = argparse.ArgumentParser(description="dswift bank client")
    parser.add_argument("--rpc", default=DEFAULT_RPC, help="CometBFT RPC address")
    parser.add_argument("--keys", type=Path, default=Path("localnet/keys"), help="directory with bank key files")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("pay", help="public payment between two banks' settlement accounts")
    p.add_argument("sender")
    p.add_argument("receiver")
    p.add_argument("amount", type=int, help="minor units (cents)")
    b = sub.add_parser("balance", help="settlement balance and nonce of a bank")
    b.add_argument("bank")
    v = sub.add_parser("verify", help="check that your balance is in your bank's audited total")
    v.add_argument("account", help="your account ID, e.g. BANKB-0001")
    v.add_argument("--observer", default=OBSERVER_RPC, help="node to read the audit root from")
    v.add_argument("--directory", type=Path, default=Path("localnet/banks.json"), help="bank ID -> URL")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    rpc: str = args.rpc
    command: str = args.command
    match command:
        case "pay":
            key_dir: Path = args.keys
            sender: str = args.sender
            receiver: str = args.receiver
            amount: int = args.amount
            pay(rpc, key_dir, sender, receiver, amount)
        case "balance":
            bank: str = args.bank
            print(bank_info(rpc, bank))
        case "verify":
            account: str = args.account
            observer: str = args.observer
            directory: Path = args.directory
            verify(observer, directory, account)
        case _:
            parser.error(f"unknown command {command}")


if __name__ == "__main__":
    main()

"""Bank command-line client: send public payments and read balances via a CometBFT node's RPC.

  uv run python -m dswift.cli balance BANKA
  uv run python -m dswift.cli pay BANKA BANKB 500
"""
import argparse
import base64
import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import cast

from dswift.core import keys
from dswift.core.tx import PublicPayment, encode_body, encode_tx

DEFAULT_RPC = "http://127.0.0.1:26657"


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


def main() -> None:
    """Command line entry point (dswift): `pay` or `balance`, talking to a node's RPC directly."""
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
        case _:
            parser.error(f"unknown command {command}")


if __name__ == "__main__":
    main()

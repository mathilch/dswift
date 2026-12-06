"""Bank key management: generate keys, save/load them, and write the genesis app_state.

Run:  uv run python -m dswift.core.keys --banks 4 --genesis <node>/config/genesis.json
(dswift-localnet does this automatically for the local network.)
"""
import argparse
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

INITIAL_BALANCE = 100_000_000  # 1,000,000.00 in minor units (cents)
DEFAULT_EXPIRY_BLOCKS = 60  # a PENDING payment expires after this many blocks (~1 min)

class KeyFileError(Exception):
    """A key file or genesis file is missing fields or is malformed."""

_RAW = serialization.Encoding.Raw


@dataclass(frozen=True)
class BankKeys:
    bank_id: str
    sign_key: Ed25519PrivateKey  # signs this bank's transactions
    enc_key: X25519PrivateKey    # decrypts payloads sent to this bank

    @property
    def sign_pubkey(self) -> bytes:
        """Public half of the signing key (goes into genesis)."""
        return self.sign_key.public_key().public_bytes(_RAW, serialization.PublicFormat.Raw)

    @property
    def enc_pubkey(self) -> bytes:
        """Public half of the encryption key (goes into genesis)."""
        return self.enc_key.public_key().public_bytes(_RAW, serialization.PublicFormat.Raw)


def generate(bank_id: str) -> BankKeys:
    """Fresh signing and encryption key pairs for one bank."""
    return BankKeys(bank_id, Ed25519PrivateKey.generate(), X25519PrivateKey.generate())


def _private_raw(key: Ed25519PrivateKey | X25519PrivateKey) -> bytes:
    """The 32 raw private key bytes."""
    return key.private_bytes(_RAW, serialization.PrivateFormat.Raw, serialization.NoEncryption())


def save(keys: BankKeys, directory: Path) -> Path:
    """Write a bank's private keys to <directory>/<bank_id>.json, readable by the owner only."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{keys.bank_id}.json"
    data = {
        "bank_id": keys.bank_id,
        "sign_private": _private_raw(keys.sign_key).hex(),
        "enc_private": _private_raw(keys.enc_key).hex(),
    }
    path.write_text(json.dumps(data, indent=2))
    path.chmod(0o600)
    return path


def load(path: Path) -> BankKeys:
    """Read a key file written by save(). Public keys are derived from the private ones."""
    raw: object = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise KeyFileError(f"{path}: expected a JSON object")
    data = cast(dict[str, object], raw)
    bank_id, sign_hex, enc_hex = data.get("bank_id"), data.get("sign_private"), data.get("enc_private")
    if not (isinstance(bank_id, str) and isinstance(sign_hex, str) and isinstance(enc_hex, str)):
        raise KeyFileError(f"{path}: missing or invalid fields")
    return BankKeys(
        bank_id,
        Ed25519PrivateKey.from_private_bytes(bytes.fromhex(sign_hex)),
        X25519PrivateKey.from_private_bytes(bytes.fromhex(enc_hex)),
    )


def app_state(banks: list[BankKeys], balance: int,
              expiry_blocks: int = DEFAULT_EXPIRY_BLOCKS) -> dict[str, object]:
    """The genesis app_state: scheme parameters plus every member bank's keys and starting balance."""
    return {
        "params": {"payment_expiry_blocks": expiry_blocks},
        "banks": [
            {
                "id": b.bank_id,
                "sign_pubkey": b.sign_pubkey.hex(),
                "enc_pubkey": b.enc_pubkey.hex(),
                "balance": balance,
            }
            for b in banks
        ],
    }


def write_genesis(genesis_path: Path, state: dict[str, object]) -> None:
    """Set app_state in an existing CometBFT genesis.json, keeping everything else."""
    raw: object = json.loads(genesis_path.read_text())
    if not isinstance(raw, dict):
        raise KeyFileError(f"{genesis_path}: expected a JSON object")
    genesis = cast(dict[str, object], raw)
    genesis["app_state"] = state
    genesis_path.write_text(json.dumps(genesis, indent=2))


def bank_ids(n: int) -> list[str]:
    """BANKA, BANKB, ... for n banks."""
    if not 1 <= n <= 26:
        raise ValueError("number of banks must be between 1 and 26")
    return [f"BANK{chr(ord('A') + i)}" for i in range(n)]


def main() -> None:
    """Command line: generate bank keys and write or print the genesis app_state.
    (dswift-localnet does this automatically.)
    """
    parser = argparse.ArgumentParser(description="Generate dswift bank keys and the genesis app_state.")
    parser.add_argument("--banks", type=int, default=5, help="number of banks (default 5)")
    parser.add_argument("--out", type=Path, default=Path("keys"), help="directory for private key files")
    parser.add_argument("--balance", type=int, default=INITIAL_BALANCE, help="starting balance, minor units")
    parser.add_argument("--genesis", type=Path, help="genesis.json to update in place; otherwise print app_state")
    args = parser.parse_args()
    # Typed locals: argparse attributes are untyped.
    n: int = args.banks
    out: Path = args.out
    balance: int = args.balance
    genesis: Path | None = args.genesis

    banks = [generate(bank_id) for bank_id in bank_ids(n)]
    for b in banks:
        print(f"wrote {save(b, out)}")

    state = app_state(banks, balance)
    if genesis is None:
        print(json.dumps(state, indent=2))
    else:
        write_genesis(genesis.expanduser(), state)
        print(f"updated app_state in {genesis}")


if __name__ == "__main__":
    main()

"""Bank keys: generate them, save/load them, and put the banks into the genesis app_state.
(dswift-localnet does all of this for the local network.)"""
import json
from dataclasses import dataclass
from pathlib import Path

from nacl.public import PrivateKey
from nacl.signing import SigningKey

from dswift.core.jsonpath import JsonError, get_hex, get_object, get_str, load_file

INITIAL_BALANCE = 100_000_000  # 1,000,000.00 in minor units (cents)
DEFAULT_EXPIRY_BLOCKS = 60  # a PENDING payment expires after this many blocks (~1 min)


@dataclass(frozen=True)
class BankKeys:
    """A bank's two key pairs, both via libsodium (PyNaCl)."""
    bank_id: str
    sign_key: SigningKey  # Ed25519: signs this bank's transactions
    enc_key: PrivateKey   # X25519: opens payloads sealed for this bank

    @property
    def sign_pubkey(self) -> bytes:
        """Public half of the signing key (goes into genesis)."""
        return bytes(self.sign_key.verify_key)

    @property
    def enc_pubkey(self) -> bytes:
        """Public half of the encryption key (goes into genesis)."""
        return bytes(self.enc_key.public_key)

    def sign(self, data: bytes) -> bytes:
        """This bank's Ed25519 signature (64 bytes) over exactly these bytes."""
        return self.sign_key.sign(data).signature


def generate(bank_id: str) -> BankKeys:
    """Fresh signing and encryption key pairs for one bank."""
    return BankKeys(bank_id, SigningKey.generate(), PrivateKey.generate())


def save(keys: BankKeys, directory: Path) -> Path:
    """Write a bank's private keys to <directory>/<bank_id>.json, readable by the owner only."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{keys.bank_id}.json"
    data = {
        "bank_id": keys.bank_id,
        "sign_private": bytes(keys.sign_key).hex(),  # the 32-byte Ed25519 seed
        "enc_private": bytes(keys.enc_key).hex(),    # the 32-byte X25519 private key
    }
    path.write_text(json.dumps(data, indent=2))
    path.chmod(0o600)
    return path


def load(path: Path) -> BankKeys:
    """Read a key file written by save(). Public keys are derived from the private ones.
    Raises JsonError if the file is malformed."""
    data = load_file(path)
    try:
        return BankKeys(get_str(data, "bank_id"), SigningKey(get_hex(data, "sign_private")),
                        PrivateKey(get_hex(data, "enc_private")))
    except ValueError as e:  # JsonError, or a key that isn't 32 bytes (PyNaCl's ValueError)
        raise JsonError(f"{path}: {e}") from e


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
    genesis = get_object(load_file(genesis_path))
    genesis["app_state"] = state
    genesis_path.write_text(json.dumps(genesis, indent=2))


def bank_ids(n: int) -> list[str]:
    """BANKA, BANKB, ... for n banks."""
    if not 1 <= n <= 26:
        raise ValueError("number of banks must be between 1 and 26")
    return [f"BANK{chr(ord('A') + i)}" for i in range(n)]


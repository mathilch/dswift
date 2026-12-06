"""Replicated application state. Immutable: every change returns a new State."""
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Self, cast


@dataclass(frozen=True)
class Bank:
    bank_id: str
    sign_pubkey: bytes  # Ed25519: verifies this bank's transactions
    enc_pubkey: bytes   # X25519: other banks encrypt payloads for this bank with it
    balance: int        # settlement balance, minor units
    nonce: int          # last used nonce; the next tx must use nonce + 1


@dataclass(frozen=True)
class State:
    banks: Mapping[str, Bank]  # Mapping = read-only to the type checker; change via with_bank()

    def with_bank(self, bank: Bank) -> Self:
        """A new State with one bank replaced."""
        return type(self)({**self.banks, bank.bank_id: bank})

    def app_hash(self) -> bytes:
        """Deterministic hash: canonical JSON (sorted keys, integers only) -> SHA-256."""
        doc = {
            b.bank_id: {"balance": b.balance, "nonce": b.nonce,
                        "sign": b.sign_pubkey.hex(), "enc": b.enc_pubkey.hex()}
            for b in self.banks.values()
        }
        return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).digest()


class GenesisError(Exception):
    """genesis.json app_state is missing or malformed."""


def _as_dict(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GenesisError(f"{what}: expected a JSON object")
    return cast(dict[str, object], value)


def from_genesis(app_state_bytes: bytes) -> State:
    """Build the initial state from the app_state that CometBFT passes to InitChain."""
    root = _as_dict(json.loads(app_state_bytes), "app_state")
    entries = root.get("banks")
    if not isinstance(entries, list):
        raise GenesisError("app_state.banks: expected a list")
    banks: dict[str, Bank] = {}
    for i, entry_raw in enumerate(cast(list[object], entries)):
        entry = _as_dict(entry_raw, f"banks[{i}]")
        bank_id, sign = entry.get("id"), entry.get("sign_pubkey")
        enc, balance = entry.get("enc_pubkey"), entry.get("balance")
        if not (isinstance(bank_id, str) and isinstance(sign, str)
                and isinstance(enc, str) and isinstance(balance, int)):
            raise GenesisError(f"banks[{i}]: missing or invalid fields")
        if bank_id in banks:
            raise GenesisError(f"duplicate bank {bank_id}")
        banks[bank_id] = Bank(bank_id, bytes.fromhex(sign), bytes.fromhex(enc), balance, nonce=0)
    return State(banks)

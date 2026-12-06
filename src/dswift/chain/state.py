"""Replicated application state. Immutable: every change returns a new State.

Performance note: each change copies the mapping it touches, which is O(n) per tx. Fine at demo
scale; step 8 measures it, and a persistent map or a per-block mutable copy is the fix if needed."""
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Self, cast


@dataclass(frozen=True)
class Bank:
    bank_id: str
    sign_pubkey: bytes  # Ed25519: verifies this bank's transactions
    enc_pubkey: bytes   # X25519: other banks encrypt payloads for this bank with it
    balance: int        # settlement balance, minor units
    nonce: int          # last used nonce; the next tx must use nonce + 1


class PaymentStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SETTLED = "settled"


@dataclass(frozen=True)
class Payment:
    """On-chain record of a private payment: who and when, plus a hash of what. Never the contents."""
    payment_id: bytes      # the pacs.008 UETR (16 bytes)
    sender: str
    receiver: str
    commitment: bytes      # H(salt || payload)
    committed_height: int  # block that contained the PaymentCommit
    status: PaymentStatus


@dataclass(frozen=True)
class AuditRoot:
    """A bank's latest proof-of-liabilities root, as accepted by the chain."""
    bank_id: str
    height: int        # block it was posted in
    root_hash: bytes
    commitment: bytes  # Pedersen commitment to the total
    total: int         # public total liabilities
    blinding: bytes    # opens the commitment to the total


@dataclass(frozen=True)
class Params:
    """Scheme rules agreed in genesis."""
    payment_expiry_blocks: int


@dataclass(frozen=True)
class State:
    params: Params
    banks: Mapping[str, Bank]          # Mapping = read-only to the type checker
    payments: Mapping[bytes, Payment]
    audits: Mapping[str, AuditRoot] = field(default_factory=dict[str, AuditRoot])  # bank ID -> latest root

    def with_bank(self, bank: Bank) -> Self:
        """A new State with one bank replaced."""
        return replace(self, banks={**self.banks, bank.bank_id: bank})

    def with_payment(self, payment: Payment) -> Self:
        """A new State with one payment added or replaced."""
        return replace(self, payments={**self.payments, payment.payment_id: payment})

    def with_audit(self, audit: AuditRoot) -> Self:
        """A new State with a bank's latest audit root replaced."""
        return replace(self, audits={**self.audits, audit.bank_id: audit})

    def app_hash(self) -> bytes:
        """Deterministic hash of everything: canonical JSON (sorted keys, ints and strings) -> SHA-256."""
        doc = {
            "params": {"payment_expiry_blocks": self.params.payment_expiry_blocks},
            "banks": {
                b.bank_id: {"balance": b.balance, "nonce": b.nonce,
                            "sign": b.sign_pubkey.hex(), "enc": b.enc_pubkey.hex()}
                for b in self.banks.values()
            },
            "payments": {
                p.payment_id.hex(): {"sender": p.sender, "receiver": p.receiver,
                                     "commitment": p.commitment.hex(),
                                     "height": p.committed_height, "status": p.status.value}
                for p in self.payments.values()
            },
            "audits": {
                a.bank_id: {"height": a.height, "root": a.root_hash.hex(), "commitment": a.commitment.hex(),
                            "total": a.total, "blinding": a.blinding.hex()}
                for a in self.audits.values()
            },
        }
        return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).digest()


EMPTY = State(Params(payment_expiry_blocks=0), banks={}, payments={})  # before InitChain


class GenesisError(Exception):
    """genesis.json app_state is missing or malformed."""


def _as_dict(value: object, what: str) -> dict[str, object]:
    """The value as a JSON object, or GenesisError."""
    if not isinstance(value, dict):
        raise GenesisError(f"{what}: expected a JSON object")
    return cast(dict[str, object], value)


def from_genesis(app_state_bytes: bytes) -> State:
    """Build the initial state from the app_state that CometBFT passes to InitChain."""
    root = _as_dict(json.loads(app_state_bytes), "app_state")

    params = _as_dict(root.get("params"), "app_state.params")
    expiry = params.get("payment_expiry_blocks")
    if not isinstance(expiry, int) or expiry <= 0:
        raise GenesisError("app_state.params.payment_expiry_blocks: expected a positive integer")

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

    return State(Params(payment_expiry_blocks=expiry), banks, payments={})

"""Replicated application state. Immutable: every change returns a new State.

Performance note: each change copies the mapping it touches, which is O(n) per tx. Fine at demo
scale; step 8 measures it, and a persistent map or a per-block mutable copy is the fix if needed."""
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Self

from dswift.core.jsonpath import JsonError, get_hex, get_int, get_list, get_str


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


# ---------- JSON: genesis in, query views out (abci.App.query writes them, clients read them) ----------

def from_genesis(app_state_bytes: bytes) -> State:
    """Build the initial state from the app_state that CometBFT passes to InitChain. Raises
    JsonError if it is malformed."""
    root: object = json.loads(app_state_bytes)
    expiry = get_int(root, "params", "payment_expiry_blocks")
    if expiry <= 0:
        raise JsonError("params.payment_expiry_blocks: must be positive")
    banks: dict[str, Bank] = {}
    for entry in get_list(root, "banks"):
        bank = Bank(get_str(entry, "id"), get_hex(entry, "sign_pubkey"), get_hex(entry, "enc_pubkey"),
                    get_int(entry, "balance"), nonce=0)
        if bank.bank_id in banks:
            raise JsonError(f"banks: duplicate bank {bank.bank_id}")
        banks[bank.bank_id] = bank
    return State(Params(payment_expiry_blocks=expiry), banks, payments={})


def bank_to_json(b: Bank) -> dict[str, object]:
    return {"id": b.bank_id, "sign_pubkey": b.sign_pubkey.hex(), "enc_pubkey": b.enc_pubkey.hex(),
            "balance": b.balance, "nonce": b.nonce}


def bank_from_json(data: object) -> Bank:
    """Inverse of bank_to_json. Raises ValueError (JsonError) if malformed; likewise below."""
    return Bank(get_str(data, "id"), get_hex(data, "sign_pubkey"), get_hex(data, "enc_pubkey"),
                get_int(data, "balance"), get_int(data, "nonce"))


def payment_to_json(p: Payment) -> dict[str, object]:
    return {"payment_id": p.payment_id.hex(), "sender": p.sender, "receiver": p.receiver,
            "commitment": p.commitment.hex(), "committed_height": p.committed_height, "status": p.status.value}


def payment_from_json(data: object) -> Payment:
    return Payment(get_hex(data, "payment_id"), get_str(data, "sender"), get_str(data, "receiver"),
                   get_hex(data, "commitment"), get_int(data, "committed_height"),
                   PaymentStatus(get_str(data, "status")))


def audit_to_json(a: AuditRoot) -> dict[str, object]:
    return {"bank_id": a.bank_id, "height": a.height, "root_hash": a.root_hash.hex(),
            "commitment": a.commitment.hex(), "total": a.total, "blinding": a.blinding.hex()}


def audit_from_json(data: object) -> AuditRoot:
    return AuditRoot(get_str(data, "bank_id"), get_int(data, "height"), get_hex(data, "root_hash"),
                     get_hex(data, "commitment"), get_int(data, "total"), get_hex(data, "blinding"))

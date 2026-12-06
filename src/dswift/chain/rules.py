"""Transaction rules: when a transaction is valid, and how it changes the state. No ABCI here."""
from dataclasses import dataclass, replace
from enum import IntEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from dswift.chain.state import State
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    PostAuditRoot,
    PublicPayment,
    Settle,
    SignedTx,
    TxDecodeError,
    decode_tx,
)


class Code(IntEnum):
    """Result codes returned to CometBFT. 0 accepts the tx; anything else rejects it."""
    OK = 0
    MALFORMED = 1
    UNKNOWN_BANK = 2
    BAD_SIGNATURE = 3
    BAD_NONCE = 4
    INVALID = 5
    INSUFFICIENT_FUNDS = 6
    NOT_IMPLEMENTED = 7


@dataclass(frozen=True)
class Rejected:
    code: Code
    log: str


def _authenticate(raw: bytes, state: State) -> SignedTx | Rejected:
    """Decode the tx and check that a member bank's key signed exactly these body bytes."""
    try:
        tx = decode_tx(raw)
    except TxDecodeError as e:
        return Rejected(Code.MALFORMED, str(e))
    bank = state.banks.get(tx.signer)
    if bank is None:
        return Rejected(Code.UNKNOWN_BANK, f"unknown signer {tx.signer!r}")
    try:
        Ed25519PublicKey.from_public_bytes(bank.sign_pubkey).verify(tx.signature, tx.body_bytes)
    except InvalidSignature:
        return Rejected(Code.BAD_SIGNATURE, "invalid signature")
    return tx


def _public_payment(state: State, sender_id: str, receiver_id: str, amount: int) -> State | Rejected:
    if amount <= 0:
        return Rejected(Code.INVALID, "amount must be positive")
    if receiver_id == sender_id:
        return Rejected(Code.INVALID, "cannot pay yourself")
    receiver = state.banks.get(receiver_id)
    if receiver is None:
        return Rejected(Code.UNKNOWN_BANK, f"unknown receiver {receiver_id!r}")
    sender = state.banks[sender_id]
    if sender.balance < amount:
        return Rejected(Code.INSUFFICIENT_FUNDS, f"balance {sender.balance} < amount {amount}")
    return (state
            .with_bank(replace(sender, balance=sender.balance - amount))
            .with_bank(replace(receiver, balance=receiver.balance + amount)))


def _apply(tx: SignedTx, state: State) -> State | Rejected:
    """Execute an authenticated tx. Pure: returns a new state or a rejection."""
    match tx.kind:
        case PublicPayment(to_bank=to_bank, amount=amount):
            return _public_payment(state, tx.signer, to_bank, amount)
        case PaymentCommit() | PaymentAck() | Settle() | PostAuditRoot():
            return Rejected(Code.NOT_IMPLEMENTED, f"{type(tx.kind).__name__} is not implemented yet")


def check_tx(raw: bytes, state: State) -> Rejected | None:
    """Mempool admission, against committed state. The nonce check is lenient (> last), so a bank
    can queue several txs before a block commits."""
    tx = _authenticate(raw, state)
    if isinstance(tx, Rejected):
        return tx
    last = state.banks[tx.signer].nonce
    if tx.nonce <= last:
        return Rejected(Code.BAD_NONCE, f"nonce {tx.nonce} already used (last {last})")
    result = _apply(tx, state)  # dry run: a first filter only; FinalizeBlock decides
    return result if isinstance(result, Rejected) else None


def deliver_tx(raw: bytes, state: State) -> tuple[State, Rejected | None]:
    """Execute one tx of a decided block. The nonce check is strict (== last + 1). A tx that passes
    the signature and nonce checks uses up its nonce even if it then fails, so one failed payment
    doesn't block the bank's next tx."""
    tx = _authenticate(raw, state)
    if isinstance(tx, Rejected):
        return state, tx
    bank = state.banks[tx.signer]
    if tx.nonce != bank.nonce + 1:
        return state, Rejected(Code.BAD_NONCE, f"expected nonce {bank.nonce + 1}, got {tx.nonce}")
    state = state.with_bank(replace(bank, nonce=tx.nonce))
    result = _apply(tx, state)
    if isinstance(result, Rejected):
        return state, result
    return result, None

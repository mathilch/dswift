"""Transaction rules: when a transaction is valid, and how it changes the state. No ABCI here."""
from dataclasses import dataclass, replace
from enum import IntEnum

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from dswift.chain.state import AuditRoot, Payment, PaymentStatus, State
from dswift.core import curve, pedersen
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

PAYMENT_ID_LEN = 16  # UETR: a UUID
COMMITMENT_LEN = 32  # SHA-256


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
    UNKNOWN_PAYMENT = 8
    DUPLICATE_PAYMENT = 9
    WRONG_STATUS = 10
    NOT_AUTHORIZED = 11


@dataclass(frozen=True)
class Rejected:
    code: Code
    log: str


def _verify(pubkey: bytes, signature: bytes, data: bytes) -> bool:
    """True if `signature` is a valid Ed25519 signature of `data` by `pubkey`."""
    try:
        Ed25519PublicKey.from_public_bytes(pubkey).verify(signature, data)
    except InvalidSignature:
        return False
    return True


def _authenticate(raw: bytes, state: State) -> SignedTx | Rejected:
    """Decode the tx and check that a member bank's key signed exactly these body bytes."""
    try:
        tx = decode_tx(raw)
    except TxDecodeError as e:
        return Rejected(Code.MALFORMED, str(e))
    bank = state.banks.get(tx.signer)
    if bank is None:
        return Rejected(Code.UNKNOWN_BANK, f"unknown signer {tx.signer!r}")
    if not _verify(bank.sign_pubkey, tx.signature, tx.body_bytes):
        return Rejected(Code.BAD_SIGNATURE, "invalid signature")
    return tx


# ---------- one function per transaction kind ----------

def _public_payment(state: State, sender_id: str, p: PublicPayment) -> State | Rejected:
    """Level 1: move `amount` between two banks' settlement accounts, if valid and covered."""
    if p.amount <= 0:
        return Rejected(Code.INVALID, "amount must be positive")
    if p.to_bank == sender_id:
        return Rejected(Code.INVALID, "cannot pay yourself")
    receiver = state.banks.get(p.to_bank)
    if receiver is None:
        return Rejected(Code.UNKNOWN_BANK, f"unknown receiver {p.to_bank!r}")
    sender = state.banks[sender_id]
    if sender.balance < p.amount:
        return Rejected(Code.INSUFFICIENT_FUNDS, f"balance {sender.balance} < amount {p.amount}")
    return (state
            .with_bank(replace(sender, balance=sender.balance - p.amount))
            .with_bank(replace(receiver, balance=receiver.balance + p.amount)))


def _payment_commit(state: State, sender_id: str, c: PaymentCommit, height: int) -> State | Rejected:
    """Register a private payment: the chain learns who pays whom, and a hash of the payload."""
    if len(c.payment_id) != PAYMENT_ID_LEN:
        return Rejected(Code.INVALID, f"payment_id must be {PAYMENT_ID_LEN} bytes (a UETR)")
    if len(c.commitment) != COMMITMENT_LEN:
        return Rejected(Code.INVALID, f"commitment must be {COMMITMENT_LEN} bytes")
    if c.to_bank == sender_id:
        return Rejected(Code.INVALID, "cannot pay yourself")
    if c.to_bank not in state.banks:
        return Rejected(Code.UNKNOWN_BANK, f"unknown receiver {c.to_bank!r}")
    if c.payment_id in state.payments:
        return Rejected(Code.DUPLICATE_PAYMENT, f"payment {c.payment_id.hex()} already exists")
    return state.with_payment(Payment(
        payment_id=c.payment_id, sender=sender_id, receiver=c.to_bank,
        commitment=c.commitment, committed_height=height, status=PaymentStatus.PENDING,
    ))


def _payment_ack(state: State, signer_id: str, a: PaymentAck) -> State | Rejected:
    """The receiver's verdict on a pending payment."""
    payment = state.payments.get(a.payment_id)
    if payment is None:
        return Rejected(Code.UNKNOWN_PAYMENT, f"unknown payment {a.payment_id.hex()}")
    if payment.receiver != signer_id:
        return Rejected(Code.NOT_AUTHORIZED, "only the receiving bank can answer a payment")
    if payment.status is not PaymentStatus.PENDING:
        return Rejected(Code.WRONG_STATUS, f"payment is {payment.status}, not pending")
    status = PaymentStatus.ACCEPTED if a.accepted else PaymentStatus.REJECTED
    return state.with_payment(replace(payment, status=status))


def _settle(state: State, tx: SignedTx, s: Settle) -> State | Rejected:
    """Net settlement between two banks: the payer signs, the payee co-signs, funds move once."""
    if tx.signer != s.payer:
        return Rejected(Code.NOT_AUTHORIZED, "the payer must sign a settlement")
    if s.payee == s.payer:
        return Rejected(Code.INVALID, "payer and payee must differ")
    payee = state.banks.get(s.payee)
    if payee is None:
        return Rejected(Code.UNKNOWN_BANK, f"unknown payee {s.payee!r}")
    if not _verify(payee.sign_pubkey, tx.co_signature, tx.body_bytes):
        return Rejected(Code.BAD_SIGNATURE, "missing or invalid payee co-signature")
    if not s.payment_ids:
        return Rejected(Code.INVALID, "nothing to settle")
    if len(set(s.payment_ids)) != len(s.payment_ids):  # the set is only counted, never iterated
        return Rejected(Code.INVALID, "duplicate payment id in settlement")
    for pid in s.payment_ids:
        payment = state.payments.get(pid)
        if payment is None:
            return Rejected(Code.UNKNOWN_PAYMENT, f"unknown payment {pid.hex()}")
        if {payment.sender, payment.receiver} != {s.payer, s.payee}:
            return Rejected(Code.INVALID, f"payment {pid.hex()} is not between {s.payer} and {s.payee}")
        if payment.status is not PaymentStatus.ACCEPTED:
            return Rejected(Code.WRONG_STATUS, f"payment {pid.hex()} is {payment.status}, not accepted")
    if s.amount < 0:  # protobuf uint64 can't be negative; checked anyway
        return Rejected(Code.INVALID, "amount must not be negative")
    payer = state.banks[s.payer]
    if payer.balance < s.amount:
        return Rejected(Code.INSUFFICIENT_FUNDS, f"balance {payer.balance} < amount {s.amount}")
    new = (state
           .with_bank(replace(payer, balance=payer.balance - s.amount))
           .with_bank(replace(payee, balance=payee.balance + s.amount)))
    for pid in s.payment_ids:
        new = new.with_payment(replace(new.payments[pid], status=PaymentStatus.SETTLED))
    return new


def _post_audit_root(state: State, bank_id: str, a: PostAuditRoot, height: int) -> State | Rejected:
    """Record a bank's proof-of-liabilities root. The chain checks that the posted total really opens
    the root commitment, so the public total is binding; customers check their own inclusion."""
    if len(a.root_hash) != 32:
        return Rejected(Code.INVALID, "root_hash must be 32 bytes")
    if not 0 <= a.total < 2**pedersen.BITS:
        return Rejected(Code.INVALID, "total out of range")
    try:
        commitment = curve.point(a.commitment)
        blinding = curve.scalar_from_bytes(a.blinding)
    except (curve.InvalidPoint, ValueError) as e:
        return Rejected(Code.INVALID, f"malformed audit root: {e}")
    if pedersen.commit(a.total, blinding) != commitment:
        return Rejected(Code.INVALID, "total doesn't open the root commitment")
    return state.with_audit(AuditRoot(bank_id, height, a.root_hash, a.commitment, a.total, a.blinding))


def _apply(tx: SignedTx, state: State, height: int) -> State | Rejected:
    """Execute an authenticated tx. Pure: returns a new state or a rejection."""
    match tx.kind:
        case PublicPayment() as p:
            return _public_payment(state, tx.signer, p)
        case PaymentCommit() as c:
            return _payment_commit(state, tx.signer, c, height)
        case PaymentAck() as a:
            return _payment_ack(state, tx.signer, a)
        case Settle() as s:
            return _settle(state, tx, s)
        case PostAuditRoot() as a:
            return _post_audit_root(state, tx.signer, a, height)


# ---------- entry points used by the ABCI app ----------

def check_tx(raw: bytes, state: State) -> Rejected | None:
    """Mempool admission, against committed state: signature and nonce only. The nonce check is
    lenient (> last), so a bank can queue several txs before a block commits.

    No dry run of the tx itself (like Cosmos SDK's CheckTx, which runs the ante handler but not the
    messages): CometBFT re-runs CheckTx on every mempool tx after each block, and a dry run against
    the new state could evict a queued tx (say, the second of two payments that only fit one at a
    time). That would leave a gap in the bank's nonces and make all its later txs fail. Executed in
    a block instead, an invalid tx is rejected there and uses up its nonce, so the sequence stays
    intact. Spam isn't a concern: only member banks can sign."""
    tx = _authenticate(raw, state)
    if isinstance(tx, Rejected):
        return tx
    last = state.banks[tx.signer].nonce
    if tx.nonce <= last:
        return Rejected(Code.BAD_NONCE, f"nonce {tx.nonce} already used (last {last})")
    return None


def deliver_tx(raw: bytes, state: State, height: int) -> tuple[State, Rejected | None]:
    """Execute one tx of a decided block. The nonce check is strict (== last + 1). A tx that passes
    the signature and nonce checks uses up its nonce even if it then fails, so one failed tx
    doesn't block the bank's next one."""
    tx = _authenticate(raw, state)
    if isinstance(tx, Rejected):
        return state, tx
    bank = state.banks[tx.signer]
    if tx.nonce != bank.nonce + 1:
        return state, Rejected(Code.BAD_NONCE, f"expected nonce {bank.nonce + 1}, got {tx.nonce}")
    state = state.with_bank(replace(bank, nonce=tx.nonce))
    result = _apply(tx, state, height)
    if isinstance(result, Rejected):
        return state, result
    return result, None


def expire_payments(state: State, height: int) -> tuple[State, list[bytes]]:
    """End of block: PENDING payments committed at h expire at the end of block h + N.
    An Ack in block h + N itself still counts, because txs run before this.
    Sorted by ID, so every node produces identical state and events."""
    deadline = height - state.params.payment_expiry_blocks
    expired = sorted(
        pid for pid, p in state.payments.items()
        if p.status is PaymentStatus.PENDING and p.committed_height <= deadline
    )
    for pid in expired:
        state = state.with_payment(replace(state.payments[pid], status=PaymentStatus.EXPIRED))
    return state, expired

"""Unit tests for the chain rules: no network, no CometBFT, just state in and state out."""
import uuid
from dataclasses import replace

from dswift.chain import rules
from dswift.chain.rules import Code
from dswift.chain.state import Bank, Params, PaymentStatus, State
from dswift.core import curve, keys, pedersen
from dswift.core.keys import BankKeys
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    PostAuditRoot,
    Settle,
    TxKind,
    encode_body,
    encode_tx,
)

A = keys.generate("BANKA")
B = keys.generate("BANKB")
EXPIRY = 5
PID = uuid.uuid4().bytes   # a UETR
COMMITMENT = bytes(32)     # content doesn't matter to the chain


def genesis() -> State:
    banks = {k.bank_id: Bank(k.bank_id, k.sign_pubkey, k.enc_pubkey, balance=1_000, nonce=0) for k in (A, B)}
    return State(Params(payment_expiry_blocks=EXPIRY), banks, payments={})


def tx(signer: BankKeys, nonce: int, kind: TxKind, co_signer: BankKeys | None = None) -> bytes:
    """A signed tx as a bank would broadcast it."""
    body = encode_body(signer.bank_id, nonce, kind)
    co_signature = co_signer.sign_key.sign(body) if co_signer else b""
    return encode_tx(body, signer.sign_key.sign(body), co_signature)


def ok(state: State, raw: bytes, height: int = 1) -> State:
    """Deliver a tx that must succeed."""
    new, rejected = rules.deliver_tx(raw, state, height)
    assert rejected is None, rejected
    return new


def fails(state: State, raw: bytes, height: int = 1) -> Code:
    """Deliver a tx that must fail; return its code."""
    _, rejected = rules.deliver_tx(raw, state, height)
    assert rejected is not None
    return rejected.code


def committed() -> State:
    return ok(genesis(), tx(A, 1, PaymentCommit(payment_id=PID, to_bank="BANKB", commitment=COMMITMENT)))


def accepted() -> State:
    return ok(committed(), tx(B, 1, PaymentAck(payment_id=PID, accepted=True, reason="")))


def settle(nonce: int, co_signer: BankKeys | None = B) -> bytes:
    return tx(A, nonce, Settle(payer="BANKA", payee="BANKB", amount=300, payment_ids=(PID,)), co_signer)


def test_commit_ack_settle() -> None:
    state = committed()
    assert state.payments[PID].status is PaymentStatus.PENDING
    state = ok(state, tx(B, 1, PaymentAck(payment_id=PID, accepted=True, reason="")))
    assert state.payments[PID].status is PaymentStatus.ACCEPTED
    state = ok(state, settle(nonce=2))
    assert state.payments[PID].status is PaymentStatus.SETTLED
    assert state.banks["BANKA"].balance == 700
    assert state.banks["BANKB"].balance == 1_300


def test_reject() -> None:
    state = ok(committed(), tx(B, 1, PaymentAck(payment_id=PID, accepted=False, reason="no such account")))
    assert state.payments[PID].status is PaymentStatus.REJECTED


def test_duplicate_payment_id() -> None:
    raw = tx(A, 2, PaymentCommit(payment_id=PID, to_bank="BANKB", commitment=COMMITMENT))
    assert fails(committed(), raw) is Code.DUPLICATE_PAYMENT


def test_only_receiver_can_ack() -> None:
    raw = tx(A, 2, PaymentAck(payment_id=PID, accepted=True, reason=""))
    assert fails(committed(), raw) is Code.NOT_AUTHORIZED


def test_settle_needs_co_signature() -> None:
    assert fails(accepted(), settle(nonce=2, co_signer=None)) is Code.BAD_SIGNATURE


def test_settle_with_wrong_co_signer() -> None:
    assert fails(accepted(), settle(nonce=2, co_signer=A)) is Code.BAD_SIGNATURE


def test_cannot_settle_pending() -> None:
    assert fails(committed(), settle(nonce=2)) is Code.WRONG_STATUS


def test_cannot_settle_twice() -> None:
    state = ok(accepted(), settle(nonce=2))
    assert fails(state, settle(nonce=3)) is Code.WRONG_STATUS


def test_replayed_tx_rejected() -> None:
    raw = tx(A, 1, PaymentCommit(payment_id=PID, to_bank="BANKB", commitment=COMMITMENT))
    assert fails(ok(genesis(), raw), raw) is Code.BAD_NONCE


def test_expiry_boundary() -> None:
    state = committed()  # committed at height 1, so it expires at the end of block 1 + EXPIRY
    state, expired = rules.expire_payments(state, 1 + EXPIRY - 1)
    assert expired == []
    state, expired = rules.expire_payments(state, 1 + EXPIRY)
    assert expired == [PID]
    assert state.payments[PID].status is PaymentStatus.EXPIRED


def test_ack_after_expiry_fails() -> None:
    state, _ = rules.expire_payments(committed(), 1 + EXPIRY)
    raw = tx(B, 1, PaymentAck(payment_id=PID, accepted=True, reason=""))
    assert fails(state, raw) is Code.WRONG_STATUS


# ---------- PostAuditRoot ----------

def audit_root(total: int, opened_total: int | None = None) -> PostAuditRoot:
    """A root whose commitment hides `total`; `opened_total` is what the bank claims publicly."""
    r = curve.random_scalar()
    claimed = total if opened_total is None else opened_total
    return PostAuditRoot(root_hash=bytes(32), commitment=pedersen.commit(total, r), total=claimed,
                         blinding=curve.scalar_bytes(r))


def test_audit_root_is_stored() -> None:
    root = audit_root(1000)
    state = ok(genesis(), tx(B, 1, root), height=7)
    stored = state.audits["BANKB"]
    assert (stored.height, stored.total, stored.commitment) == (7, 1000, root.commitment)


def test_audit_root_with_wrong_total_is_rejected() -> None:
    assert fails(genesis(), tx(B, 1, audit_root(1000, opened_total=900))) == Code.INVALID


def test_audit_root_with_bad_point_is_rejected() -> None:
    root = replace(audit_root(1000), commitment=bytes(32))
    assert fails(genesis(), tx(B, 1, root)) == Code.INVALID

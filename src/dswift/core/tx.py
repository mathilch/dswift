"""Domain types for dswift transactions, plus conversion to and from the protobuf wire format.

This is the only module that imports protobuf; the rest of the app works with these dataclasses.
"""

from dataclasses import dataclass
from typing import assert_never

from google.protobuf.message import DecodeError as ProtoDecodeError

from dswiftpb import tx_pb2

# ---------- transaction kinds ----------


@dataclass(frozen=True)
class PublicPayment:
    """Level 1: amount visible on-chain, settled immediately."""

    to_bank: str
    amount: int  # minor units (cents)
    debtor_account: str = ""
    creditor_account: str = ""


@dataclass(frozen=True)
class PaymentCommit:
    """Level 2: only a salted hash of the off-chain payload goes on-chain."""

    payment_id: bytes
    to_bank: str
    commitment: bytes  # H(salt || payload)


@dataclass(frozen=True)
class PaymentAck:
    """Receiver's verdict on a committed payment."""

    payment_id: bytes
    accepted: bool
    reason: str


@dataclass(frozen=True)
class Settle:
    """Net settlement of accepted payments; signed by payer, co-signed by payee."""

    payer: str
    payee: str
    amount: int
    payment_ids: tuple[bytes, ...]  # tuple, not list, so the dataclass stays immutable


@dataclass(frozen=True)
class PostAuditRoot:
    """A bank's proof-of-liabilities root: Merkle root plus the commitment to its total, opened."""

    root_hash: bytes
    commitment: bytes
    total: int
    blinding: bytes


type TxKind = PublicPayment | PaymentCommit | PaymentAck | Settle | PostAuditRoot


@dataclass(frozen=True)
class SignedTx:
    signer: str
    nonce: int
    kind: TxKind
    body_bytes: bytes  # the exact bytes that were signed; verify signatures over these
    signature: bytes
    co_signature: bytes  # empty unless Settle


class TxDecodeError(Exception):
    """Raised when incoming bytes are not a structurally valid dswift transaction."""


# ---------- incoming: wire bytes -> domain ----------


def _decode_kind(body: tx_pb2.TxBody) -> TxKind:
    """Map the protobuf oneof to a domain type."""
    match body.WhichOneof("kind"):
        case "public_payment":
            p = body.public_payment
            return PublicPayment(to_bank=p.to_bank, amount=p.amount,
                                 debtor_account=p.debtor_account, creditor_account=p.creditor_account)        
        case "payment_commit":
            c = body.payment_commit
            return PaymentCommit(
                payment_id=c.payment_id, to_bank=c.to_bank, commitment=c.commitment
            )
        case "payment_ack":
            a = body.payment_ack
            return PaymentAck(
                payment_id=a.payment_id, accepted=a.accepted, reason=a.reason
            )
        case "settle":
            s = body.settle
            return Settle(
                payer=s.payer,
                payee=s.payee,
                amount=s.amount,
                payment_ids=tuple(s.payment_ids),
            )
        case "post_audit_root":
            a = body.post_audit_root
            return PostAuditRoot(root_hash=a.root_hash, commitment=a.commitment, total=a.total, blinding=a.blinding)
        case None:
            raise TxDecodeError("tx body has no kind")
        case other:
            raise TxDecodeError(f"unsupported tx kind: {other}")


def decode_tx(raw: bytes) -> SignedTx:
    """Parse a transaction as it arrives in CheckTx/FinalizeBlock. Checks structure only, not rules."""
    try:
        envelope = tx_pb2.Tx.FromString(raw)
        body = tx_pb2.TxBody.FromString(envelope.body)
    except ProtoDecodeError as e:
        raise TxDecodeError("malformed tx bytes") from e
    return SignedTx(
        signer=body.signer,
        nonce=body.nonce,
        kind=_decode_kind(body),
        body_bytes=envelope.body,
        signature=envelope.signature,
        co_signature=envelope.co_signature,
    )


# ---------- outgoing: domain -> wire bytes ----------


def encode_body(signer: str, nonce: int, kind: TxKind) -> bytes:
    """Build the body bytes a bank signs."""
    body = tx_pb2.TxBody(signer=signer, nonce=nonce)
    match kind:
        case PublicPayment(to_bank=to_bank, amount=amount, debtor_account=debtor, creditor_account=creditor):
            body.public_payment.CopyFrom(tx_pb2.PublicPayment(
                to_bank=to_bank, amount=amount, debtor_account=debtor, creditor_account=creditor))
        case PaymentCommit(payment_id=pid, to_bank=to_bank, commitment=commitment):
            body.payment_commit.CopyFrom(
                tx_pb2.PaymentCommit(
                    payment_id=pid, to_bank=to_bank, commitment=commitment
                )
            )
        case PaymentAck(payment_id=pid, accepted=accepted, reason=reason):
            body.payment_ack.CopyFrom(
                tx_pb2.PaymentAck(payment_id=pid, accepted=accepted, reason=reason)
            )
        case Settle(payer=payer, payee=payee, amount=amount, payment_ids=ids):
            body.settle.CopyFrom(
                tx_pb2.Settle(
                    payer=payer, payee=payee, amount=amount, payment_ids=list(ids)
                )
            )
        case PostAuditRoot(root_hash=root_hash, commitment=commitment, total=total, blinding=blinding):
            body.post_audit_root.CopyFrom(tx_pb2.PostAuditRoot(
                root_hash=root_hash, commitment=commitment, total=total, blinding=blinding))
        case _:
            assert_never(kind)  # type checker error if a TxKind variant is not handled
    return body.SerializeToString()


def encode_tx(body_bytes: bytes, signature: bytes, co_signature: bytes = b"") -> bytes:
    """Wrap signed body bytes in the envelope that is broadcast to CometBFT."""
    return tx_pb2.Tx(
        body=body_bytes, signature=signature, co_signature=co_signature
    ).SerializeToString()

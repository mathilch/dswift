from google.protobuf.internal import containers as _containers
from google.protobuf import descriptor as _descriptor
from google.protobuf import message as _message
from collections.abc import Iterable as _Iterable, Mapping as _Mapping
from typing import ClassVar as _ClassVar, Optional as _Optional, Union as _Union

DESCRIPTOR: _descriptor.FileDescriptor

class Tx(_message.Message):
    __slots__ = ("body", "signature", "co_signature")
    BODY_FIELD_NUMBER: _ClassVar[int]
    SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    CO_SIGNATURE_FIELD_NUMBER: _ClassVar[int]
    body: bytes
    signature: bytes
    co_signature: bytes
    def __init__(self, body: _Optional[bytes] = ..., signature: _Optional[bytes] = ..., co_signature: _Optional[bytes] = ...) -> None: ...

class TxBody(_message.Message):
    __slots__ = ("signer", "nonce", "public_payment", "payment_commit", "payment_ack", "settle", "post_audit_root")
    SIGNER_FIELD_NUMBER: _ClassVar[int]
    NONCE_FIELD_NUMBER: _ClassVar[int]
    PUBLIC_PAYMENT_FIELD_NUMBER: _ClassVar[int]
    PAYMENT_COMMIT_FIELD_NUMBER: _ClassVar[int]
    PAYMENT_ACK_FIELD_NUMBER: _ClassVar[int]
    SETTLE_FIELD_NUMBER: _ClassVar[int]
    POST_AUDIT_ROOT_FIELD_NUMBER: _ClassVar[int]
    signer: str
    nonce: int
    public_payment: PublicPayment
    payment_commit: PaymentCommit
    payment_ack: PaymentAck
    settle: Settle
    post_audit_root: PostAuditRoot
    def __init__(self, signer: _Optional[str] = ..., nonce: _Optional[int] = ..., public_payment: _Optional[_Union[PublicPayment, _Mapping]] = ..., payment_commit: _Optional[_Union[PaymentCommit, _Mapping]] = ..., payment_ack: _Optional[_Union[PaymentAck, _Mapping]] = ..., settle: _Optional[_Union[Settle, _Mapping]] = ..., post_audit_root: _Optional[_Union[PostAuditRoot, _Mapping]] = ...) -> None: ...

class PublicPayment(_message.Message):
    __slots__ = ("to_bank", "amount", "debtor_account", "creditor_account")
    TO_BANK_FIELD_NUMBER: _ClassVar[int]
    AMOUNT_FIELD_NUMBER: _ClassVar[int]
    DEBTOR_ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    CREDITOR_ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    to_bank: str
    amount: int
    debtor_account: str
    creditor_account: str
    def __init__(self, to_bank: _Optional[str] = ..., amount: _Optional[int] = ..., debtor_account: _Optional[str] = ..., creditor_account: _Optional[str] = ...) -> None: ...

class PaymentCommit(_message.Message):
    __slots__ = ("payment_id", "to_bank", "commitment")
    PAYMENT_ID_FIELD_NUMBER: _ClassVar[int]
    TO_BANK_FIELD_NUMBER: _ClassVar[int]
    COMMITMENT_FIELD_NUMBER: _ClassVar[int]
    payment_id: bytes
    to_bank: str
    commitment: bytes
    def __init__(self, payment_id: _Optional[bytes] = ..., to_bank: _Optional[str] = ..., commitment: _Optional[bytes] = ...) -> None: ...

class PaymentAck(_message.Message):
    __slots__ = ("payment_id", "accepted", "reason")
    PAYMENT_ID_FIELD_NUMBER: _ClassVar[int]
    ACCEPTED_FIELD_NUMBER: _ClassVar[int]
    REASON_FIELD_NUMBER: _ClassVar[int]
    payment_id: bytes
    accepted: bool
    reason: str
    def __init__(self, payment_id: _Optional[bytes] = ..., accepted: _Optional[bool] = ..., reason: _Optional[str] = ...) -> None: ...

class Settle(_message.Message):
    __slots__ = ("payer", "payee", "amount", "payment_ids")
    PAYER_FIELD_NUMBER: _ClassVar[int]
    PAYEE_FIELD_NUMBER: _ClassVar[int]
    AMOUNT_FIELD_NUMBER: _ClassVar[int]
    PAYMENT_IDS_FIELD_NUMBER: _ClassVar[int]
    payer: str
    payee: str
    amount: int
    payment_ids: _containers.RepeatedScalarFieldContainer[bytes]
    def __init__(self, payer: _Optional[str] = ..., payee: _Optional[str] = ..., amount: _Optional[int] = ..., payment_ids: _Optional[_Iterable[bytes]] = ...) -> None: ...

class PostAuditRoot(_message.Message):
    __slots__ = ("root_hash",)
    ROOT_HASH_FIELD_NUMBER: _ClassVar[int]
    root_hash: bytes
    def __init__(self, root_hash: _Optional[bytes] = ...) -> None: ...

class PaymentPayload(_message.Message):
    __slots__ = ("payment_id", "end_to_end_id", "amount", "currency", "debtor_name", "debtor_account", "debtor_agent", "creditor_name", "creditor_account", "creditor_agent", "remittance_info")
    PAYMENT_ID_FIELD_NUMBER: _ClassVar[int]
    END_TO_END_ID_FIELD_NUMBER: _ClassVar[int]
    AMOUNT_FIELD_NUMBER: _ClassVar[int]
    CURRENCY_FIELD_NUMBER: _ClassVar[int]
    DEBTOR_NAME_FIELD_NUMBER: _ClassVar[int]
    DEBTOR_ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    DEBTOR_AGENT_FIELD_NUMBER: _ClassVar[int]
    CREDITOR_NAME_FIELD_NUMBER: _ClassVar[int]
    CREDITOR_ACCOUNT_FIELD_NUMBER: _ClassVar[int]
    CREDITOR_AGENT_FIELD_NUMBER: _ClassVar[int]
    REMITTANCE_INFO_FIELD_NUMBER: _ClassVar[int]
    payment_id: bytes
    end_to_end_id: str
    amount: int
    currency: str
    debtor_name: str
    debtor_account: str
    debtor_agent: str
    creditor_name: str
    creditor_account: str
    creditor_agent: str
    remittance_info: str
    def __init__(self, payment_id: _Optional[bytes] = ..., end_to_end_id: _Optional[str] = ..., amount: _Optional[int] = ..., currency: _Optional[str] = ..., debtor_name: _Optional[str] = ..., debtor_account: _Optional[str] = ..., debtor_agent: _Optional[str] = ..., creditor_name: _Optional[str] = ..., creditor_account: _Optional[str] = ..., creditor_agent: _Optional[str] = ..., remittance_info: _Optional[str] = ...) -> None: ...

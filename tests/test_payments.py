"""Bank-side private payment logic, with a fake chain: no network, no CometBFT.

Covers the receiver (verify before storing, answer, credit exactly once), the sender (debit,
commit, refund on rejection/expiry) and the payee's co-signing check."""
import asyncio
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from dswift.bank import ledger
from dswift.bank.chain_client import ChainPayment, Cosigner, TxResult
from dswift.bank.payments import NotYetCommitted, PaymentEngine, PaymentError
from dswift.bank.store import Direction, LocalStatus, Store, StoredPayment
from dswift.bank.watcher import Block, PaymentExpired, apply_block
from dswift.core import crypto, keys, pacs008
from dswift.core.keys import BankKeys
from dswift.core.pacs008 import CreditTransfer
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    Settle,
    SignedTx,
    TxKind,
    decode_tx,
    encode_body,
    encode_tx,
)

A = keys.generate("BANKA")
B = keys.generate("BANKB")
KEYS = {"BANKA": A, "BANKB": B}
DIRECTORY = {"BANKA": "http://bank-a.invalid", "BANKB": "http://bank-b.invalid"}


class FakeChain:
    """Answers queries from a dict and records submitted txs instead of sending them. A submitted
    PaymentCommit or PaymentAck updates the on-chain records, as a real block would."""

    def __init__(self, bank_id: str) -> None:
        self.bank_id = bank_id
        self.payments: dict[bytes, ChainPayment] = {}
        self.submitted: list[TxKind] = []
        self.gate: asyncio.Event | None = None  # if set, submissions wait for it (a tx in the mempool)

    async def enc_pubkey(self, bank_id: str) -> bytes:
        return KEYS[bank_id].enc_pubkey

    async def payment(self, payment_id: bytes) -> ChainPayment | None:
        return self.payments.get(payment_id)

    async def submit(self, kind: TxKind, cosign: Cosigner | None = None) -> TxResult:
        self.submitted.append(kind)
        if self.gate is not None:
            await self.gate.wait()
        match kind:
            case PaymentCommit(payment_id=pid, to_bank=to_bank, commitment=commitment):
                self.payments[pid] = ChainPayment(self.bank_id, to_bank, commitment, 1, "pending")
            case PaymentAck(payment_id=pid, accepted=accepted) if pid in self.payments:
                self.payments[pid] = replace(self.payments[pid], status="accepted" if accepted else "rejected")
            case _:
                pass
        return TxResult(ok=True, code=0, height=1, log="")


@dataclass
class Bank:
    engine: PaymentEngine
    store: Store
    chain: FakeChain
    height: int = 0

    def apply(self, *txs: SignedTx, events: tuple[PaymentExpired, ...] = ()) -> None:
        """Feed the next block to the bank's watcher logic."""
        self.height += 1
        assert apply_block(self.store, Block(self.height, txs, events), self.engine.handle_block)

    def balance(self, account_id: str) -> int:
        with self.store.transaction() as tx:
            return ledger.get(tx, account_id).balance

    def payment(self, payment_id: bytes) -> StoredPayment | None:
        with self.store.transaction() as tx:
            return tx.get_payment(payment_id)


def make_bank(keys_: BankKeys, path: Path, owner: str, deposit: int) -> Bank:
    store = Store(path)
    with store.transaction() as tx:
        ledger.open_account(tx, keys_.bank_id, owner, deposit)  # <BANK>-0001
    chain = FakeChain(keys_.bank_id)
    return Bank(PaymentEngine(keys_, store, chain, DIRECTORY), store, chain)


@pytest.fixture
def bank_a(tmp_path: Path) -> Iterator[Bank]:
    bank = make_bank(A, tmp_path / "a.sqlite", "Alice", 1_000)
    yield bank
    asyncio.run(bank.engine.aclose())
    bank.store.close()


@pytest.fixture
def bank_b(tmp_path: Path) -> Iterator[Bank]:
    bank = make_bank(B, tmp_path / "b.sqlite", "Bob", 0)
    yield bank
    asyncio.run(bank.engine.aclose())
    bank.store.close()


def signed(signer: BankKeys, kind: TxKind) -> SignedTx:
    """A tx as it appears in a committed block."""
    body = encode_body(signer.bank_id, 1, kind)
    return decode_tx(encode_tx(body, signer.sign_key.sign(body)))


@dataclass(frozen=True)
class Sealed:
    payment_id: bytes
    salt: bytes
    payload: bytes
    sealed: bytes


def payload_from_a(amount: int = 250, creditor_account: str = "BANKB-0001") -> Sealed:
    ct = CreditTransfer(
        msg_id="BANKA-MSG", created=datetime(2026, 12, 6, 12, tzinfo=UTC), uetr=uuid.uuid4(),
        end_to_end_id="NOTPROVIDED", amount=amount, currency="EUR",
        debtor_name="Alice", debtor_account="BANKA-0001", debtor_bank="BANKA",
        creditor_name="Bob", creditor_account=creditor_account, creditor_bank="BANKB")
    salt, payload = crypto.new_salt(), pacs008.build(ct)
    return Sealed(ct.payment_id, salt, payload, crypto.seal_payload(B.enc_pubkey, ct.payment_id, salt, payload))


def commit_on_chain(bank: Bank, p: Sealed, payload: bytes | None = None) -> None:
    commitment = crypto.commit(p.salt, payload if payload is not None else p.payload)
    bank.chain.payments[p.payment_id] = ChainPayment("BANKA", "BANKB", commitment, 1, "pending")


# ---------- receiver ----------

def test_payload_before_commit_is_refused_for_retry(bank_b: Bank) -> None:
    p = payload_from_a()
    with pytest.raises(NotYetCommitted):
        asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    assert bank_b.payment(p.payment_id) is None


def test_early_payload_is_refused_before_decrypting(bank_b: Bank) -> None:
    """Not committed yet: refused for retry without touching the ciphertext (garbage here)."""
    with pytest.raises(NotYetCommitted):
        asyncio.run(bank_b.engine.receive("BANKA", uuid.uuid4().bytes, b"not a ciphertext"))


def test_repeated_delivery_is_acknowledged_without_redoing_it(bank_b: Bank) -> None:
    p = payload_from_a()
    commit_on_chain(bank_b, p)
    asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, b"not a ciphertext"))  # no error: already stored
    stored = bank_b.payment(p.payment_id)
    assert stored is not None and stored.amount == 250


def test_matching_payload_is_stored(bank_b: Bank) -> None:
    p = payload_from_a()
    commit_on_chain(bank_b, p)
    asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    stored = bank_b.payment(p.payment_id)
    assert stored is not None and stored.status is LocalStatus.RECEIVED and stored.amount == 250


def test_payload_not_matching_the_chain_is_refused(bank_b: Bank) -> None:
    p = payload_from_a()
    commit_on_chain(bank_b, p, payload=b"<Document>something else</Document>")
    with pytest.raises(PaymentError):
        asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    assert bank_b.payment(p.payment_id) is None


def test_payload_with_wrong_sender_is_refused(bank_b: Bank) -> None:
    p = payload_from_a()
    commit_on_chain(bank_b, p)
    with pytest.raises(PaymentError):
        asyncio.run(bank_b.engine.receive("BANKC", p.payment_id, p.sealed))


def test_known_creditor_is_accepted_and_credited_once(bank_b: Bank) -> None:
    p = payload_from_a()
    commit_on_chain(bank_b, p)
    asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    asyncio.run(bank_b.engine.reconcile_once())
    assert bank_b.chain.submitted == [PaymentAck(payment_id=p.payment_id, accepted=True, reason="")]
    assert bank_b.balance("BANKB-0001") == 0  # not yet: only when the ack is in a block
    ack = signed(B, PaymentAck(payment_id=p.payment_id, accepted=True, reason=""))
    bank_b.apply(ack)
    assert bank_b.balance("BANKB-0001") == 250
    bank_b.apply(ack)  # even if the same ack showed up again, no second credit
    assert bank_b.balance("BANKB-0001") == 250
    stored = bank_b.payment(p.payment_id)
    assert stored is not None and stored.status is LocalStatus.ACCEPTED


def test_unknown_creditor_is_rejected(bank_b: Bank) -> None:
    p = payload_from_a(creditor_account="BANKB-9999")
    commit_on_chain(bank_b, p)
    asyncio.run(bank_b.engine.receive("BANKA", p.payment_id, p.sealed))
    asyncio.run(bank_b.engine.reconcile_once())
    [answer] = bank_b.chain.submitted
    assert isinstance(answer, PaymentAck) and not answer.accepted


# ---------- sender ----------

def send_from_alice(bank_a: Bank, amount: int = 250) -> bytes:
    async def go() -> bytes:
        pid = await bank_a.engine.send("BANKA-0001", "BANKB", "BANKB-0001", "Bob", amount)
        await asyncio.sleep(0)  # let the background first attempt (the PaymentCommit) run
        return pid
    return asyncio.run(go())


def test_send_debits_commits_and_queues_payload(bank_a: Bank) -> None:
    pid = send_from_alice(bank_a)
    assert bank_a.balance("BANKA-0001") == 750
    stored = bank_a.payment(pid)
    assert stored is not None and stored.status is LocalStatus.CREATED
    [commit] = bank_a.chain.submitted
    assert isinstance(commit, PaymentCommit)
    assert commit.commitment == crypto.commit(stored.salt, stored.payload)
    with bank_a.store.transaction() as tx:
        [delivery] = tx.deliveries()
    # Only BANKB can open the queued payload, and it is exactly what was committed to.
    opened = crypto.open_payload(B.enc_key, pid, delivery.sealed)
    assert crypto.verify_commitment(commit.commitment, opened.salt, opened.payload)


def test_slow_commit_is_not_resubmitted(bank_a: Bank) -> None:
    """While the first PaymentCommit is still in flight, a reconcile pass doesn't submit another."""
    async def go() -> None:
        gate = bank_a.chain.gate = asyncio.Event()
        await bank_a.engine.send("BANKA-0001", "BANKB", "BANKB-0001", "Bob", 250)
        await asyncio.sleep(0)               # the first attempt starts and waits "in the mempool"
        await bank_a.engine.reconcile_once()  # the payment is still CREATED
        gate.set()
        await asyncio.sleep(0)
    asyncio.run(go())
    assert len(bank_a.chain.submitted) == 1


def attempts(bank: Bank) -> int:
    with bank.store.transaction() as tx:
        [delivery] = tx.deliveries()
    return delivery.attempts


def test_payload_is_delivered_only_once_committed(bank_a: Bank) -> None:
    """Before the commit is on-chain the receiver could only refuse it, so it isn't even tried."""
    pid = send_from_alice(bank_a)
    asyncio.run(bank_a.engine.reconcile_once())
    assert attempts(bank_a) == 0  # still CREATED
    bank_a.apply(signed(A, PaymentCommit(payment_id=pid, to_bank="BANKB", commitment=bytes(32))))
    asyncio.run(bank_a.engine.reconcile_once())
    assert attempts(bank_a) == 1  # PENDING: tried (BANKB's address doesn't resolve in tests)


def test_landed_commit_is_not_resubmitted(bank_a: Bank) -> None:
    """The commit is in a block but the watcher hasn't seen it yet (still CREATED locally)."""
    send_from_alice(bank_a)
    asyncio.run(bank_a.engine.reconcile_once())
    assert len(bank_a.chain.submitted) == 1


def test_send_more_than_balance_changes_nothing(bank_a: Bank) -> None:
    with pytest.raises(ledger.InsufficientFunds):
        send_from_alice(bank_a, amount=5_000)
    assert bank_a.balance("BANKA-0001") == 1_000
    assert bank_a.chain.submitted == []


def test_rejection_refunds_the_sender(bank_a: Bank) -> None:
    pid = send_from_alice(bank_a)
    bank_a.apply(signed(A, PaymentCommit(payment_id=pid, to_bank="BANKB", commitment=bytes(32))))
    stored = bank_a.payment(pid)
    assert stored is not None and stored.status is LocalStatus.PENDING
    bank_a.apply(signed(B, PaymentAck(payment_id=pid, accepted=False, reason="no such account")))
    assert bank_a.balance("BANKA-0001") == 1_000
    stored = bank_a.payment(pid)
    assert stored is not None and stored.status is LocalStatus.REJECTED
    with bank_a.store.transaction() as tx:
        assert tx.deliveries() == []  # nothing left to deliver


def test_expiry_refunds_the_sender(bank_a: Bank) -> None:
    pid = send_from_alice(bank_a)
    bank_a.apply(signed(A, PaymentCommit(payment_id=pid, to_bank="BANKB", commitment=bytes(32))))
    bank_a.apply(events=(PaymentExpired(pid),))
    assert bank_a.balance("BANKA-0001") == 1_000
    stored = bank_a.payment(pid)
    assert stored is not None and stored.status is LocalStatus.EXPIRED


# ---------- settlement co-signing (BANKB is the payee) ----------

def accepted_incoming(bank_b: Bank, amount: int) -> bytes:
    pid = uuid.uuid4().bytes
    with bank_b.store.transaction() as tx:
        tx.insert_payment(StoredPayment(pid, Direction.IN, "BANKA", "BANKB-0001", amount, bytes(32),
                                        b"<Document/>", LocalStatus.ACCEPTED))
    return pid


def settle_body(amount: int, *ids: bytes) -> bytes:
    return encode_body("BANKA", 7, Settle(payer="BANKA", payee="BANKB", amount=amount, payment_ids=ids))


def test_cosign_when_amount_matches_our_records(bank_b: Bank) -> None:
    ids = (accepted_incoming(bank_b, 250), accepted_incoming(bank_b, 100))
    body = settle_body(350, *ids)
    signature = bank_b.engine.cosign(body)
    Ed25519PublicKey.from_public_bytes(B.sign_pubkey).verify(signature, body)  # raises if invalid


def test_cosign_refuses_wrong_amount(bank_b: Bank) -> None:
    pid = accepted_incoming(bank_b, 250)
    with pytest.raises(PaymentError):
        bank_b.engine.cosign(settle_body(999, pid))


def test_cosign_refuses_payment_we_dont_know(bank_b: Bank) -> None:
    with pytest.raises(PaymentError):
        bank_b.engine.cosign(settle_body(250, uuid.uuid4().bytes))

"""Bank storage: accounts, rollback, durability across restarts, exactly-once block processing."""
from collections.abc import Iterator
from pathlib import Path

import pytest

from dswift.bank import ledger
from dswift.bank.ledger import InsufficientFunds, UnknownAccount
from dswift.bank.node import Block
from dswift.bank.store import Direction, LocalStatus, Store, StoredPayment, Tx
from dswift.bank.watcher import OutOfOrderBlock, apply_block

BOB = "BANKB-0001"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "bank.sqlite")
    with s.transaction() as tx:
        ledger.open_account(tx, "BANKB", "Bob", 0)  # BANKB-0001
    yield s
    s.close()


def balance(store: Store, account_id: str = BOB) -> int:
    with store.transaction() as tx:
        return ledger.get(tx, account_id).balance


def empty_block(height: int) -> Block:
    return Block(height=height, time=0.0, txs=(), expired=())


# ---------- accounts ----------

def test_credit_and_debit(store: Store) -> None:
    with store.transaction() as tx:
        ledger.credit(tx, BOB, 500)
        ledger.debit(tx, BOB, 200)
    assert balance(store) == 300


def test_insufficient_funds_changes_nothing(store: Store) -> None:
    with pytest.raises(InsufficientFunds), store.transaction() as tx:
        ledger.debit(tx, BOB, 1)
    assert balance(store) == 0


def test_unknown_account(store: Store) -> None:
    with pytest.raises(UnknownAccount), store.transaction() as tx:
        ledger.credit(tx, "BANKB-9999", 1)


def test_failed_transaction_rolls_back_everything(store: Store) -> None:
    with pytest.raises(RuntimeError), store.transaction() as tx:
        ledger.credit(tx, BOB, 500)
        ledger.open_account(tx, "BANKB", "Carol", 0)
        raise RuntimeError("crash halfway")
    assert balance(store) == 0
    with store.transaction() as tx:
        assert [a.owner for a in ledger.accounts(tx)] == ["Bob"]


def test_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "bank.sqlite"
    first = Store(path)
    with first.transaction() as tx:
        ledger.open_account(tx, "BANKB", "Bob", 700)
        tx.set_last_height(42)
    first.close()

    second = Store(path)  # a restarted bank
    assert balance(second) == 700
    assert second.last_height() == 42
    second.close()


# ---------- payments and outbox ----------

def test_payment_insert_is_idempotent(store: Store) -> None:
    payment = StoredPayment(payment_id=bytes(16), direction=Direction.IN, counterparty="BANKA",
                            local_account=BOB, amount=250, salt=bytes(32), payload=b"<Document/>",
                            status=LocalStatus.RECEIVED)
    with store.transaction() as tx:
        assert tx.insert_payment(payment)
        assert not tx.insert_payment(payment)  # the same payload delivered twice
        tx.set_payment_status(payment.payment_id, LocalStatus.ACCEPTED)
    with store.transaction() as tx:
        stored = tx.get_payment(payment.payment_id)
        assert stored is not None and stored.status is LocalStatus.ACCEPTED


def test_outbox(store: Store) -> None:
    payment = StoredPayment(payment_id=bytes(16), direction=Direction.OUT, counterparty="BANKA",
                            local_account=BOB, amount=250, salt=bytes(32), payload=b"<Document/>",
                            status=LocalStatus.CREATED)
    with store.transaction() as tx:
        tx.insert_payment(payment)
        tx.enqueue_delivery(payment.payment_id, "BANKA", b"sealed")
        tx.record_attempt(payment.payment_id)
    with store.transaction() as tx:
        [delivery] = tx.deliveries()
        assert (delivery.receiver, delivery.attempts) == ("BANKA", 1)
        tx.mark_delivered(payment.payment_id)
    with store.transaction() as tx:
        assert tx.deliveries() == []


# ---------- exactly-once block processing ----------

def credit_bob(tx: Tx, block: Block) -> None:
    ledger.credit(tx, BOB, 100)


def test_block_applied_exactly_once(store: Store) -> None:
    assert apply_block(store, empty_block(1), credit_bob)
    assert not apply_block(store, empty_block(1), credit_bob)  # replay after a restart: skipped
    assert balance(store) == 100
    assert store.last_height() == 1


def test_crash_mid_block_applies_nothing(store: Store) -> None:
    def credit_then_crash(tx: Tx, block: Block) -> None:
        ledger.credit(tx, BOB, 100)
        raise RuntimeError("process killed halfway through the block")

    with pytest.raises(RuntimeError):
        apply_block(store, empty_block(1), credit_then_crash)
    assert balance(store) == 0          # the credit was rolled back ...
    assert store.last_height() == 0     # ... and the block is still marked as not done
    assert apply_block(store, empty_block(1), credit_bob)  # so the retry applies it, once
    assert balance(store) == 100


def test_blocks_must_be_applied_in_order(store: Store) -> None:
    with pytest.raises(OutOfOrderBlock):
        apply_block(store, empty_block(2), credit_bob)

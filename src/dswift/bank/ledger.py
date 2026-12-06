"""Customer accounts, on top of the bank's store.

Every function takes the current transaction, so ledger changes commit or roll back together with
whatever else that transaction does (e.g. marking a block as processed)."""
from dswift.bank.store import Account, Tx


class LedgerError(Exception):
    """A ledger operation was refused."""


class UnknownAccount(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    pass


def open_account(tx: Tx, bank_id: str, owner: str, deposit: int) -> Account:
    """Open an account with an initial cash deposit."""
    if deposit < 0:
        raise LedgerError("deposit must not be negative")
    account = Account(f"{bank_id}-{tx.count_accounts() + 1:04d}", owner, deposit)
    tx.insert_account(account)
    return account


def get(tx: Tx, account_id: str) -> Account:
    """The account, or UnknownAccount if it doesn't exist."""
    account = tx.get_account(account_id)
    if account is None:
        raise UnknownAccount(f"unknown account {account_id!r}")
    return account


def debit(tx: Tx, account_id: str, amount: int) -> None:
    """Take `amount` from an account. Refused, and nothing changes, if the balance is too low."""
    if amount <= 0:
        raise LedgerError("amount must be positive")
    account = get(tx, account_id)
    if account.balance < amount:
        raise InsufficientFunds(f"balance {account.balance} < amount {amount}")
    tx.set_balance(account_id, account.balance - amount)


def credit(tx: Tx, account_id: str, amount: int) -> None:
    """Add `amount` to an account."""
    if amount <= 0:
        raise LedgerError("amount must be positive")
    account = get(tx, account_id)
    tx.set_balance(account_id, account.balance + amount)


def transfer(tx: Tx, source: str, target: str, amount: int) -> None:
    """Move money between two accounts of this bank; checks both exist before changing anything."""
    get(tx, target)
    debit(tx, source, amount)
    credit(tx, target, amount)


def accounts(tx: Tx) -> list[Account]:
    """All accounts (the Merkle sum tree in step 6 is built from these)."""
    return tx.accounts()

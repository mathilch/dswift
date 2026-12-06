"""A bank's internal customer ledger. Off-chain: only this bank sees it."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Account:
    account_id: str  # e.g. "BANKA-0001"
    owner: str
    balance: int     # minor units


class LedgerError(Exception):
    """A ledger operation was refused."""


class UnknownAccount(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    pass


class Ledger:
    """In-memory customer accounts. The bank service owns exactly one."""

    def __init__(self, bank_id: str) -> None:
        self.bank_id = bank_id
        self._accounts: dict[str, Account] = {}

    def open(self, owner: str, deposit: int) -> Account:
        """Open an account with an initial cash deposit."""
        if deposit < 0:
            raise LedgerError("deposit must not be negative")
        account = Account(f"{self.bank_id}-{len(self._accounts) + 1:04d}", owner, deposit)
        self._accounts[account.account_id] = account
        return account

    def get(self, account_id: str) -> Account:
        account = self._accounts.get(account_id)
        if account is None:
            raise UnknownAccount(f"unknown account {account_id!r}")
        return account

    def debit(self, account_id: str, amount: int) -> None:
        account = self.get(account_id)
        if account.balance < amount:
            raise InsufficientFunds(f"balance {account.balance} < amount {amount}")
        self._accounts[account_id] = replace(account, balance=account.balance - amount)

    def credit(self, account_id: str, amount: int) -> None:
        account = self.get(account_id)
        self._accounts[account_id] = replace(account, balance=account.balance + amount)

    def transfer(self, source: str, target: str, amount: int) -> None:
        """Move money between two accounts of this bank; checks both exist before changing anything."""
        self.get(target)
        self.debit(source, amount)
        self.credit(target, amount)

    def accounts(self) -> list[Account]:
        """All accounts (the Merkle sum tree in step 6 is built from these)."""
        return list(self._accounts.values())

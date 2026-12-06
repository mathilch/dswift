"""A bank's durable storage (SQLite). The only module that touches SQL: rows become dataclasses here.

Durability: WAL journal with synchronous=FULL, so a committed transaction survives a crash or a
power cut. Atomicity: every change happens inside `with store.transaction() as tx:`, and either all
of it is saved or none of it. The watcher relies on this for exactly-once block processing.

Threading: one connection, used only from the asyncio event loop's thread. sqlite3's default
same-thread check stays on, so accidental use from another thread fails loudly.
"""
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    owner      TEXT NOT NULL,
    balance    INTEGER NOT NULL CHECK (balance >= 0)   -- last line of defence against overdrafts
);
CREATE TABLE IF NOT EXISTS payments (
    payment_id    BLOB PRIMARY KEY,                     -- UETR, 16 bytes
    direction     TEXT NOT NULL CHECK (direction IN ('out', 'in')),
    counterparty  TEXT NOT NULL,                        -- the other bank
    local_account TEXT NOT NULL,                        -- our customer: debtor (out) or creditor (in)
    amount        INTEGER NOT NULL CHECK (amount > 0),
    salt          BLOB NOT NULL,
    payload       BLOB NOT NULL,                        -- pacs.008 XML exactly as committed on-chain
    status        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (                     -- sealed payloads not yet delivered
    payment_id BLOB PRIMARY KEY REFERENCES payments (payment_id),
    receiver   TEXT NOT NULL,
    sealed     BLOB NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0
);
"""


class StoreError(Exception):
    """The database returned something that doesn't match the schema."""


# ---------- row types ----------

@dataclass(frozen=True)
class Account:
    account_id: str  # e.g. "BANKA-0001"
    owner: str
    balance: int     # minor units


class Direction(StrEnum):
    OUT = "out"
    IN = "in"


class LocalStatus(StrEnum):
    """A payment's status as this bank sees it (the chain's status plus local-only steps)."""
    CREATED = "created"    # out: customer debited and payment stored, not yet committed on-chain
    PENDING = "pending"    # out: committed on-chain, waiting for the receiver's answer
    RECEIVED = "received"  # in: payload received and verified against the on-chain commitment, not yet answered
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"
    SETTLED = "settled"


@dataclass(frozen=True)
class StoredPayment:
    payment_id: bytes
    direction: Direction
    counterparty: str
    local_account: str
    amount: int
    salt: bytes
    payload: bytes
    status: LocalStatus


@dataclass(frozen=True)
class Delivery:
    """An outbox entry: a sealed payload still to be delivered to `receiver`."""
    payment_id: bytes
    receiver: str
    sealed: bytes
    attempts: int


# ---------- typed conversion of SQLite values ----------

def _str(value: object) -> str:
    """A TEXT value, or StoreError if the database holds something else."""
    if not isinstance(value, str):
        raise StoreError(f"expected TEXT, got {type(value).__name__}")
    return value


def _int(value: object) -> int:
    """An INTEGER value, or StoreError if the database holds something else."""
    if not isinstance(value, int):
        raise StoreError(f"expected INTEGER, got {type(value).__name__}")
    return value


def _bytes(value: object) -> bytes:
    """A BLOB value, or StoreError if the database holds something else."""
    if not isinstance(value, bytes):
        raise StoreError(f"expected BLOB, got {type(value).__name__}")
    return value


def _account(row: tuple[object, ...]) -> Account:
    """Row (account_id, owner, balance) -> Account."""
    return Account(account_id=_str(row[0]), owner=_str(row[1]), balance=_int(row[2]))


def _payment(row: tuple[object, ...]) -> StoredPayment:
    """Row from the payments table -> StoredPayment."""
    return StoredPayment(
        payment_id=_bytes(row[0]), direction=Direction(_str(row[1])), counterparty=_str(row[2]),
        local_account=_str(row[3]), amount=_int(row[4]), salt=_bytes(row[5]),
        payload=_bytes(row[6]), status=LocalStatus(_str(row[7])),
    )


# ---------- operations inside one transaction ----------

class Tx:
    """Everything you can do to the store. Only obtainable from Store.transaction()."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        """Wraps the connection while a transaction is open. Created only by Store.transaction()."""
        self._conn = conn

    # --- watcher progress ---

    def last_height(self) -> int:
        """The last block whose effects are fully applied (0 = none yet)."""
        row: tuple[object, ...] | None = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'last_height'").fetchone()
        return 0 if row is None else _int(row[0])

    def set_last_height(self, height: int) -> None:
        """Record that block `height` is fully applied. Same transaction as the block's effects."""
        self._conn.execute(
            "INSERT INTO meta (key, value) VALUES ('last_height', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (height,))

    # --- accounts ---

    def count_accounts(self) -> int:
        """Number of accounts (used to number new ones)."""
        row: tuple[object, ...] = self._conn.execute("SELECT COUNT(*) FROM accounts").fetchone()
        return _int(row[0])

    def insert_account(self, account: Account) -> None:
        """Add a new account. Fails if the ID already exists."""
        self._conn.execute("INSERT INTO accounts (account_id, owner, balance) VALUES (?, ?, ?)",
                           (account.account_id, account.owner, account.balance))

    def get_account(self, account_id: str) -> Account | None:
        """One account, or None."""
        row: tuple[object, ...] | None = self._conn.execute(
            "SELECT account_id, owner, balance FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        return None if row is None else _account(row)

    def set_balance(self, account_id: str, balance: int) -> None:
        """Overwrite an account's balance. The CHECK constraint refuses negative values."""
        self._conn.execute("UPDATE accounts SET balance = ? WHERE account_id = ?", (balance, account_id))

    def accounts(self) -> list[Account]:
        """All accounts, sorted by ID."""
        rows: list[tuple[object, ...]] = self._conn.execute(
            "SELECT account_id, owner, balance FROM accounts ORDER BY account_id").fetchall()
        return [_account(r) for r in rows]

    # --- payments ---

    def insert_payment(self, p: StoredPayment) -> bool:
        """Store a payment. False if one with this ID already exists (e.g. a payload delivered twice)."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO payments "
            "(payment_id, direction, counterparty, local_account, amount, salt, payload, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (p.payment_id, p.direction.value, p.counterparty, p.local_account, p.amount,
             p.salt, p.payload, p.status.value))
        return cur.rowcount == 1

    def get_payment(self, payment_id: bytes) -> StoredPayment | None:
        """One payment by ID, or None."""
        row: tuple[object, ...] | None = self._conn.execute(
            "SELECT payment_id, direction, counterparty, local_account, amount, salt, payload, status "
            "FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
        return None if row is None else _payment(row)

    def set_payment_status(self, payment_id: bytes, status: LocalStatus) -> None:
        """Change a payment's local status."""
        self._conn.execute("UPDATE payments SET status = ? WHERE payment_id = ?", (status.value, payment_id))

    def payments(self, status: LocalStatus | None = None) -> list[StoredPayment]:
        """All payments, or only those with `status`, sorted by ID."""
        query = ("SELECT payment_id, direction, counterparty, local_account, amount, salt, payload, status "
                 "FROM payments")
        rows: list[tuple[object, ...]] = (
            self._conn.execute(query + " ORDER BY payment_id").fetchall() if status is None
            else self._conn.execute(query + " WHERE status = ? ORDER BY payment_id", (status.value,)).fetchall())
        return [_payment(r) for r in rows]

    # --- outbox ---

    def enqueue_delivery(self, payment_id: bytes, receiver: str, sealed: bytes) -> None:
        """Queue a sealed payload for delivery (ignored if already queued)."""
        self._conn.execute("INSERT OR IGNORE INTO outbox (payment_id, receiver, sealed) VALUES (?, ?, ?)",
                           (payment_id, receiver, sealed))

    def deliveries(self) -> list[Delivery]:
        """Everything still waiting to be delivered."""
        rows: list[tuple[object, ...]] = self._conn.execute(
            "SELECT payment_id, receiver, sealed, attempts FROM outbox ORDER BY payment_id").fetchall()
        return [Delivery(_bytes(r[0]), _str(r[1]), _bytes(r[2]), _int(r[3])) for r in rows]

    def record_attempt(self, payment_id: bytes) -> None:
        """Count one failed delivery attempt."""
        self._conn.execute("UPDATE outbox SET attempts = attempts + 1 WHERE payment_id = ?", (payment_id,))

    def mark_delivered(self, payment_id: bytes) -> None:
        """The receiver confirmed: remove the payload from the outbox."""
        self._conn.execute("DELETE FROM outbox WHERE payment_id = ?", (payment_id,))


# ---------- the store ----------

class Store:
    def __init__(self, path: Path) -> None:
        """Open (or create) the database file, set the durability options, create missing tables."""
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: no implicit transactions; transaction() issues BEGIN/COMMIT itself.
        self._conn = sqlite3.connect(path, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA synchronous = FULL")  # fsync on every commit: a bank can't lose one
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        """Close the database (on shutdown)."""
        self._conn.close()

    @contextmanager
    def transaction(self) -> Generator[Tx, None, None]:
        """All-or-nothing: commits if the block finishes, rolls back on any exception.
        BEGIN IMMEDIATE takes the write lock up front, so two transactions can't interleave."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield Tx(self._conn)
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    def last_height(self) -> int:
        """The watcher's progress, read in its own short transaction."""
        with self.transaction() as tx:
            return tx.last_height()

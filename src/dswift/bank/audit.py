"""Proof of liabilities, bank side: build the committed sum tree over all accounts, post its root
on-chain, and serve each customer their inclusion proof.

Flow of one audit:
  1. snapshot all balances (one short DB transaction)
  2. build the tree off the event loop, because range proofs are CPU-heavy (~50 ms per node)
  3. post PostAuditRoot; the chain checks that the total opens the root commitment
  4. keep the tree in memory: GET /proofs/{account} answers from the audit that is on-chain
A restarted bank has no audit in memory until its first audit runs, which happens right at startup.
"""
import asyncio
import logging
from dataclasses import dataclass
from typing import Protocol

from dswift.bank import ledger
from dswift.bank.chain_client import Cosigner, TxResult
from dswift.bank.store import Store
from dswift.core import curve
from dswift.core.liabilities import Audit, InclusionProof, build_audit, prove
from dswift.core.tx import PostAuditRoot, TxKind

AUDIT_INTERVAL = 60.0  # seconds between automatic audits
log = logging.getLogger("dswift.audit")


class AuditError(Exception):
    """No audit is available, or the account isn't in it."""


class Submitter(Protocol):
    """The one thing the auditor needs from the chain."""
    async def submit(self, kind: TxKind, cosign: Cosigner | None = None) -> TxResult:
        """Sign and submit a tx, then wait for its block."""
        ...


@dataclass(frozen=True)
class PostedAudit:
    audit: Audit
    height: int | None  # block the root was posted in
    accounts: int       # real accounts in the tree (the rest are dummies)


class Auditor:
    def __init__(self, bank_id: str, store: Store, chain: Submitter) -> None:
        """The bank's auditor. Holds the latest audit whose root is on-chain."""
        self.bank_id = bank_id
        self._store = store
        self._chain = chain
        self._latest: PostedAudit | None = None
        self._lock = asyncio.Lock()  # one audit at a time

    @property
    def latest(self) -> PostedAudit | None:
        """The audit currently on-chain, if any."""
        return self._latest

    async def run_audit(self) -> PostedAudit:
        """Snapshot, build, post. Raises AuditError if the chain rejects the root."""
        async with self._lock:
            with self._store.transaction() as tx:
                balances = {a.account_id: a.balance for a in ledger.accounts(tx)}
            audit = await asyncio.to_thread(build_audit, balances)  # CPU-heavy: off the event loop
            root = audit.root
            result = await self._chain.submit(PostAuditRoot(
                root_hash=root.root_hash, commitment=root.commitment, total=root.total,
                blinding=curve.scalar_bytes(root.blinding)))
            if not result.ok:
                raise AuditError(f"chain rejected the audit root: {result.log}")
            self._latest = PostedAudit(audit, result.height, len(balances))
            log.info("audit posted in block %s: %d accounts, total %d", result.height, len(balances), root.total)
            return self._latest

    def proof(self, account_id: str) -> tuple[PostedAudit, InclusionProof]:
        """A customer's inclusion proof from the audit that is on-chain."""
        posted = self._latest
        if posted is None:
            raise AuditError("no audit has been posted yet")
        try:
            return posted, prove(posted.audit, account_id)
        except KeyError as e:
            raise AuditError(f"{account_id} is not in the latest audit (opened after it?)") from e

    async def run(self) -> None:
        """Forever: audit at startup, then every AUDIT_INTERVAL seconds."""
        while True:
            try:
                await self.run_audit()
            except Exception:
                log.exception("audit failed; will retry")
            await asyncio.sleep(AUDIT_INTERVAL)

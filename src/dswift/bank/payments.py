"""Private payments, bank side: send, deliver, receive, answer, react, settle.

The pattern, everywhere: write the intent to the store first, then do the network step, and let a
reconcile loop retry any step that didn't finish (the outbox pattern). Every network step is
idempotent, keyed by the payment's UETR, so retrying after a crash is always safe:
  - re-submitting a PaymentCommit fails harmlessly as DUPLICATE_PAYMENT
  - re-delivering a payload is stored once (INSERT OR IGNORE)
  - re-submitting a PaymentAck fails harmlessly as WRONG_STATUS
Customer money moves only when the chain confirms it, inside the watcher's exactly-once block
transaction (handle_block). The one exception: the sender's customer is debited up front, when the
payment is created, and refunded if the chain rejects it or it expires.

Payment lifecycle, sender side:   CREATED -> PENDING -> ACCEPTED -> SETTLED,
                                  or PENDING -> REJECTED / EXPIRED (customer refunded)
Payment lifecycle, receiver side: RECEIVED -> ACCEPTED (customer credited) -> SETTLED,
                                  or RECEIVED -> REJECTED / EXPIRED
"""
import asyncio
import base64
import contextlib
import logging
import uuid
from collections.abc import Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import httpx

from dswift.bank import ledger
from dswift.bank.chain_client import ChainPayment, Cosigner, TxResult, field
from dswift.bank.ledger import LedgerError
from dswift.bank.store import Delivery, Direction, LocalStatus, Store, StoredPayment, Tx
from dswift.bank.watcher import Block, PaymentExpired
from dswift.chain.rules import Code
from dswift.core import crypto, pacs008
from dswift.core.keys import BankKeys
from dswift.core.pacs008 import CreditTransfer
from dswift.core.tx import (
    PaymentAck,
    PaymentCommit,
    PublicPayment,
    Settle,
    TxKind,
    decode_tx,
    encode_tx,
)

RECONCILE_INTERVAL = 0.5  # seconds between retry passes (sooner when one of our commits lands)
DELIVERY_CONCURRENCY = 32  # payloads being posted to other banks at once
CURRENCY = "EUR"
log = logging.getLogger("dswift.payments")


class PaymentError(Exception):
    """A payment request was refused (bad input, wrong bank, mismatch with the chain, ...)."""


class NotYetCommitted(PaymentError):
    """A payload arrived before its PaymentCommit is on-chain. The sender retries."""


class Chain(Protocol):
    """What the engine needs from the chain (ChainClient implements it; tests use a fake)."""
    async def enc_pubkey(self, bank_id: str) -> bytes:
        """A bank's encryption key, from chain state."""
        ...
    async def payment(self, payment_id: bytes) -> ChainPayment | None:
        """A payment's on-chain record, or None if it isn't committed."""
        ...
    async def submit(self, kind: TxKind, cosign: Cosigner | None = None) -> TxResult:
        """Sign and submit a tx, then wait for its block."""
        ...


@dataclass(frozen=True)
class SettlementResult:
    payer: str
    payee: str
    amount: int
    payments: int
    height: int | None


# Chain rejections that may succeed on retry. Anything else is final.
_TRANSIENT = {None, Code.BAD_NONCE}


def uetr_str(payment_id: bytes) -> str:
    """16 payment-ID bytes -> the UETR as text (for URLs and logs)."""
    return str(uuid.UUID(bytes=payment_id))


class PaymentEngine:
    def __init__(self, keys: BankKeys, store: Store, chain: Chain, directory: Mapping[str, str]) -> None:
        """Everything the bank needs for private payments: its keys, its database, its chain node,
        and where the other banks' services are.
        """
        self.bank_id = keys.bank_id
        self._keys = keys
        self._store = store
        self._chain = chain
        self._directory = directory  # bank ID -> base URL of that bank's service
        self._http = httpx.AsyncClient(timeout=10)
        # Payments with a chain submission in flight. The reconcile loop skips them, so a commit or
        # answer that is merely slow (still in the mempool) isn't submitted a second time.
        self._committing: set[bytes] = set()
        self._answering: set[bytes] = set()
        self._background: set[asyncio.Task[None]] = set()  # keeps first-attempt tasks alive
        self._wake = asyncio.Event()  # set when one of our commits lands: deliver without waiting

    async def aclose(self) -> None:
        """Stop first attempts still running and close the HTTP client used to talk to other banks."""
        for task in self._background:
            task.cancel()
        await self._http.aclose()

    def _url(self, bank_id: str) -> str:
        """Base URL of another bank's service, from the bank directory."""
        url = self._directory.get(bank_id)
        if url is None:
            raise PaymentError(f"no address for bank {bank_id!r}")
        return url

    # ---------- sending ----------

    async def send(self, debtor_account: str, to_bank: str, creditor_account: str, creditor_name: str,
                   amount: int, end_to_end_id: str = "NOTPROVIDED", remittance_info: str = "") -> bytes:
        """Create a private payment. Debits the customer, stores the payment and its sealed payload
        in one transaction, then submits the PaymentCommit. Returns the payment ID (UETR bytes)."""
        if to_bank == self.bank_id:
            raise PaymentError("use an internal transfer for payments within the bank")
        self._url(to_bank)  # fail early for unknown banks
        receiver_key = await self._chain.enc_pubkey(to_bank)  # network first: no awaits inside a transaction
        uetr = uuid.uuid4()
        salt = crypto.new_salt()
        with self._store.transaction() as tx:
            debtor = ledger.get(tx, debtor_account)
            payload = pacs008.build(CreditTransfer(
                msg_id=f"{self.bank_id}-{uetr.hex[:20]}", created=datetime.now(UTC).replace(microsecond=0),
                uetr=uetr, end_to_end_id=end_to_end_id, amount=amount, currency=CURRENCY,
                debtor_name=debtor.owner, debtor_account=debtor_account, debtor_bank=self.bank_id,
                creditor_name=creditor_name, creditor_account=creditor_account, creditor_bank=to_bank,
                remittance_info=remittance_info,
            ))
            ledger.debit(tx, debtor_account, amount)
            tx.insert_payment(StoredPayment(
                payment_id=uetr.bytes, direction=Direction.OUT, counterparty=to_bank,
                local_account=debtor_account, amount=amount, salt=salt, payload=payload,
                status=LocalStatus.CREATED))
            tx.enqueue_delivery(uetr.bytes, to_bank, crypto.seal_payload(receiver_key, uetr.bytes, salt, payload))
        # First attempt now, in the background: the customer gets an answer without waiting for a
        # block (or for a halted chain). The reconcile loop retries if this attempt fails.
        self._spawn(self._submit_commit(uetr.bytes, first=True))
        return uetr.bytes

    def _spawn(self, step: Coroutine[None, None, None]) -> None:
        """Run a first attempt in the background, keeping a reference so it isn't garbage-collected."""
        task = asyncio.create_task(step)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _submit_commit(self, payment_id: bytes, first: bool = False) -> None:
        """Put a CREATED payment's commitment on-chain. Idempotent; skipped while an earlier
        attempt is still in flight. `first`: the attempt right after creation, which can't have
        landed yet, so it skips asking the chain."""
        if payment_id in self._committing:
            return
        self._committing.add(payment_id)
        try:
            await self._commit_once(payment_id, first)
        finally:
            self._committing.discard(payment_id)

    async def _commit_once(self, payment_id: bytes, first: bool) -> None:
        """One attempt at _submit_commit: submit, then refund if the chain rejects it for good."""
        with self._store.transaction() as tx:
            p = tx.get_payment(payment_id)
        if p is None or p.status is not LocalStatus.CREATED:
            return
        if not first and await self._chain.payment(payment_id) is not None:
            return  # a retry: it landed already, the watcher just hasn't moved it to PENDING yet
        result = await self._chain.submit(PaymentCommit(
            payment_id=payment_id, to_bank=p.counterparty, commitment=crypto.commit(p.salt, p.payload)))
        if result.ok or result.code == Code.DUPLICATE_PAYMENT or result.code in _TRANSIENT:
            return  # on-chain (the watcher moves it to PENDING), or retried on the next pass
        with self._store.transaction() as tx:  # rejected for good: give the money back
            current = tx.get_payment(payment_id)
            if current is not None and current.status is LocalStatus.CREATED:
                ledger.credit(tx, p.local_account, p.amount)
                tx.set_payment_status(payment_id, LocalStatus.REJECTED)
                tx.mark_delivered(payment_id)
        log.warning("payment %s rejected by the chain (%s); refunded %s", uetr_str(payment_id), result.log, p.local_account)

    async def _deliver(self) -> None:
        """Post queued sealed payloads to their receivers, concurrently, once their commitment is
        on-chain (PENDING: our watcher has seen it). Earlier, the receiver could only refuse them
        (409). Undelivered ones are retried on later passes; outcomes are written in one transaction."""
        with self._store.transaction() as tx:
            ready = [d for d in tx.deliveries()
                     if (p := tx.get_payment(d.payment_id)) is not None and p.status is LocalStatus.PENDING]
        if not ready:
            return
        limit = asyncio.Semaphore(DELIVERY_CONCURRENCY)

        async def post(d: Delivery) -> bool:
            """One delivery attempt; True if the receiver stored it (200)."""
            async with limit:
                try:
                    resp = await self._http.post(f"{self._url(d.receiver)}/payloads", json={
                        "sender": self.bank_id, "payment_id": uetr_str(d.payment_id),
                        "sealed": base64.b64encode(d.sealed).decode()})
                except httpx.HTTPError as e:
                    log.info("delivery of %s to %s failed (%s); will retry", uetr_str(d.payment_id), d.receiver, e)
                    return False
            if resp.status_code not in (200, 409):  # 409: the receiver's node hasn't seen the commit yet
                log.warning("delivery of %s to %s refused: %s", uetr_str(d.payment_id), d.receiver, resp.text)
            return resp.status_code == 200

        outcomes = await asyncio.gather(*(post(d) for d in ready))
        with self._store.transaction() as tx:
            for d, delivered in zip(ready, outcomes, strict=True):
                if delivered:
                    tx.mark_delivered(d.payment_id)
                else:
                    tx.record_attempt(d.payment_id)

    # ---------- receiving ----------

    async def receive(self, sender: str, payment_id: bytes, sealed: bytes) -> None:
        """A payload from another bank. Stored only if it matches the commitment that the sender
        signed on-chain, so a third party can't plant a fake payload for a real payment.
        Cheap checks first: a repeat of a payload we already stored is acknowledged at once, and one
        that arrives before its commitment is refused (409) before any decryption work."""
        with self._store.transaction() as tx:
            if tx.get_payment(payment_id) is not None:
                return  # already stored: the sender just didn't see our 200
        on_chain = await self._chain.payment(payment_id)
        if on_chain is None:
            raise NotYetCommitted("commitment not on-chain yet")
        if on_chain.sender != sender or on_chain.receiver != self.bank_id:
            raise PaymentError("on-chain payment is between different banks")
        opened = crypto.open_payload(self._keys.enc_key, payment_id, sealed)  # DecryptionError
        ct = pacs008.parse(opened.payload)                                     # Pacs008Error
        if ct.payment_id != payment_id:
            raise PaymentError("UETR in the payload doesn't match the payment ID")
        if ct.debtor_bank != sender or ct.creditor_bank != self.bank_id:
            raise PaymentError("payload names different banks than the delivery")
        if not crypto.verify_commitment(on_chain.commitment, opened.salt, opened.payload):
            raise PaymentError("payload doesn't match the on-chain commitment")
        with self._store.transaction() as tx:
            if tx.insert_payment(StoredPayment(
                payment_id=payment_id, direction=Direction.IN, counterparty=sender,
                local_account=ct.creditor_account, amount=ct.amount, salt=opened.salt,
                payload=opened.payload, status=LocalStatus.RECEIVED)):
                log.info("received payment %s: %d from %s for %s", uetr_str(payment_id), ct.amount, sender,
                         ct.creditor_account)
        self._spawn(self._answer(payment_id, first=True))  # first attempt now; the reconcile loop retries

    async def _answer(self, payment_id: bytes, first: bool = False) -> None:
        """Accept or reject a verified incoming payment on-chain. The customer is credited only when
        the watcher sees our accepting PaymentAck in a block. Skipped while an earlier answer is in
        flight. `first`: the attempt right after receive(), which just read the payment from the
        chain, so it skips asking again (if it expired meanwhile, the ack fails harmlessly)."""
        if payment_id in self._answering:
            return
        self._answering.add(payment_id)
        try:
            await self._answer_once(payment_id, first)
        finally:
            self._answering.discard(payment_id)

    async def _answer_once(self, payment_id: bytes, first: bool) -> None:
        """One attempt at _answer."""
        with self._store.transaction() as tx:
            p = tx.get_payment(payment_id)
            if p is None or p.status is not LocalStatus.RECEIVED:
                return
            creditor_exists = tx.get_account(p.local_account) is not None
        if not first:
            on_chain = await self._chain.payment(payment_id)
            if on_chain is None or on_chain.status != "pending":
                return  # already answered or expired; the watcher records the outcome
        result = await self._chain.submit(PaymentAck(
            payment_id=payment_id, accepted=creditor_exists,
            reason="" if creditor_exists else "creditor account not found"))
        if not result.ok and result.code not in _TRANSIENT and result.code != Code.WRONG_STATUS:
            log.warning("answer to %s rejected by the chain: %s", uetr_str(payment_id), result.log)

    # ---------- reacting to committed blocks (exactly once, inside the block's transaction) ----------

    def handle_block(self, tx: Tx, block: Block) -> None:
        """Apply one committed block's effects for this bank. The watcher calls this exactly once
        per block, inside the block's database transaction.

        What each committed tx means for us:
          PublicPayment to us   -> credit our customer
          PaymentCommit by us   -> our payment is on-chain: CREATED -> PENDING
          PaymentAck            -> an answer to our payment, or our own answer becoming final (_on_ack)
          Settle involving us   -> the listed payments are settled
        And block events:
          payment_expired       -> refund (as sender) or close (as receiver) (_on_expired)
        """
        for signed in block.txs:
            match signed.kind:
                case PublicPayment(to_bank=to_bank, amount=amount, creditor_account=creditor) if (
                    to_bank == self.bank_id and creditor
                ):
                    try:
                        ledger.credit(tx, creditor, amount)
                        log.info("block %d: credited %s with %d from %s", block.height, creditor, amount, signed.signer)
                    except LedgerError:
                        log.warning("block %d: unknown creditor %s: %d from %s held in suspense",
                                    block.height, creditor, amount, signed.signer)
                case PaymentCommit(payment_id=pid) if signed.signer == self.bank_id:
                    self._transition(tx, pid, {LocalStatus.CREATED}, LocalStatus.PENDING)
                    self._wake.set()  # its payload can be delivered now
                case PaymentAck(payment_id=pid, accepted=accepted):
                    self._on_ack(tx, pid, signed.signer, accepted)
                case Settle(payer=payer, payee=payee, payment_ids=ids) if self.bank_id in (payer, payee):
                    for pid in ids:
                        self._transition(tx, pid, {LocalStatus.ACCEPTED}, LocalStatus.SETTLED)
                    log.info("block %d: settled %d payments between %s and %s", block.height, len(ids), payer, payee)
                case _:
                    pass
        for event in block.events:
            match event:
                case PaymentExpired(payment_id=pid):
                    self._on_expired(tx, pid)

    def _transition(self, tx: Tx, payment_id: bytes, allowed: set[LocalStatus], new: LocalStatus) -> StoredPayment | None:
        """Move a payment to `new` if it's in one of the `allowed` states; otherwise leave it alone."""
        p = tx.get_payment(payment_id)
        if p is None or p.status not in allowed:
            return None
        tx.set_payment_status(payment_id, new)
        return p

    def _on_ack(self, tx: Tx, payment_id: bytes, signer: str, accepted: bool) -> None:
        """A PaymentAck landed in a block. Two cases:
          - the receiver answered OUR payment: accepted -> ACCEPTED, rejected -> refund our customer
          - OUR answer to an incoming payment is final: accepted -> credit our customer (only now)
        """
        p = tx.get_payment(payment_id)
        if p is None:
            return
        if p.direction is Direction.OUT and signer == p.counterparty:  # the receiver answered our payment
            if accepted:
                self._transition(tx, payment_id, {LocalStatus.CREATED, LocalStatus.PENDING}, LocalStatus.ACCEPTED)
            elif self._transition(tx, payment_id, {LocalStatus.CREATED, LocalStatus.PENDING}, LocalStatus.REJECTED):
                ledger.credit(tx, p.local_account, p.amount)  # refund
                tx.mark_delivered(payment_id)
                log.info("payment %s rejected by %s; refunded %s", uetr_str(payment_id), signer, p.local_account)
        elif p.direction is Direction.IN and signer == self.bank_id:  # our own answer is now final
            if accepted and self._transition(tx, payment_id, {LocalStatus.RECEIVED}, LocalStatus.ACCEPTED):
                ledger.credit(tx, p.local_account, p.amount)
                log.info("payment %s accepted: credited %s with %d", uetr_str(payment_id), p.local_account, p.amount)
            elif not accepted:
                self._transition(tx, payment_id, {LocalStatus.RECEIVED}, LocalStatus.REJECTED)

    def _on_expired(self, tx: Tx, payment_id: bytes) -> None:
        """A payment passed its deadline unanswered. As sender: refund our customer and stop
        delivering the payload. As receiver: just close it.
        """
        p = tx.get_payment(payment_id)
        if p is None:
            return
        if p.direction is Direction.OUT:
            if self._transition(tx, payment_id, {LocalStatus.CREATED, LocalStatus.PENDING}, LocalStatus.EXPIRED):
                ledger.credit(tx, p.local_account, p.amount)  # refund
                tx.mark_delivered(payment_id)
                log.info("payment %s expired; refunded %s", uetr_str(payment_id), p.local_account)
        else:
            self._transition(tx, payment_id, {LocalStatus.RECEIVED}, LocalStatus.EXPIRED)

    # ---------- settlement ----------

    def _net_with(self, tx: Tx, counterparty: str) -> tuple[int, tuple[bytes, ...]]:
        """What we owe `counterparty` net (negative: they owe us), over accepted, unsettled payments."""
        accepted = [p for p in tx.payments(LocalStatus.ACCEPTED) if p.counterparty == counterparty]
        net = sum(p.amount if p.direction is Direction.OUT else -p.amount for p in accepted)
        return net, tuple(p.payment_id for p in accepted)  # ordered by payment ID (the store sorts)

    async def settle(self, counterparty: str, delegated: bool = False) -> SettlementResult:
        """Settle all accepted payments with `counterparty` as one net transfer. The payer signs, so
        if they owe us, we ask them to run it; the payee co-signs only if the amount matches its records."""
        url = self._url(counterparty)
        with self._store.transaction() as tx:
            net, ids = self._net_with(tx, counterparty)
        if not ids:
            raise PaymentError(f"nothing to settle with {counterparty}")
        if net < 0:
            if delegated:  # they asked us, but by our records they're the payer: don't bounce it back
                raise PaymentError(f"by our records {counterparty} owes us {-net}; they must settle")
            resp = await self._http.post(f"{url}/settlements/{self.bank_id}", params={"delegated": "true"})
            data: object = resp.json()
            if resp.status_code != 200:
                raise PaymentError(f"{counterparty} could not settle: {field(data, 'detail')}")
            payer, payee, amount = field(data, "payer"), field(data, "payee"), field(data, "amount")
            count, height = field(data, "payments"), field(data, "block")
            if not (isinstance(payer, str) and isinstance(payee, str) and isinstance(amount, int)
                    and isinstance(count, int)):
                raise PaymentError(f"unexpected response from {counterparty}")
            return SettlementResult(payer, payee, amount, count, height if isinstance(height, int) else None)

        async def cosign(body: bytes) -> bytes:
            """Ask the payee to co-sign the settlement body. ChainClient.submit calls this under the
            nonce lock, after building the body and before broadcasting.
            """
            resp = await self._http.post(f"{url}/settlements/cosign", json={"body": body.hex()})
            data: object = resp.json()
            signature = field(data, "co_signature")
            if resp.status_code != 200 or not isinstance(signature, str):
                raise PaymentError(f"{counterparty} refused to co-sign: {field(data, 'detail')}")
            return bytes.fromhex(signature)

        result = await self._chain.submit(
            Settle(payer=self.bank_id, payee=counterparty, amount=net, payment_ids=ids), cosign=cosign)
        if not result.ok:
            raise PaymentError(f"chain rejected the settlement: {result.log}")
        return SettlementResult(self.bank_id, counterparty, net, len(ids), result.height)

    def cosign(self, body: bytes) -> bytes:
        """Co-sign a settlement where we are the payee, after checking it against OUR records:
        every listed payment must be accepted here, and the amount must be the net we compute."""
        signed = decode_tx(encode_tx(body, b""))  # parse the body the payer wants us to sign
        match signed.kind:
            case Settle(payer=payer, payee=payee, amount=amount, payment_ids=ids) if (
                payee == self.bank_id and signed.signer == payer
            ):
                pass
            case _:
                raise PaymentError("not a settlement with us as payee")
        with self._store.transaction() as tx:
            expected = 0
            for pid in ids:
                p = tx.get_payment(pid)
                if p is None or p.status is not LocalStatus.ACCEPTED or p.counterparty != payer:
                    raise PaymentError(f"payment {uetr_str(pid)} is not an accepted payment with {payer} here")
                expected += p.amount if p.direction is Direction.IN else -p.amount  # IN: payer paid us
        if amount != expected:
            raise PaymentError(f"amount {amount} doesn't match our records ({expected})")
        return self._keys.sign_key.sign(body)

    # ---------- the reconcile loop ----------

    async def reconcile_once(self) -> None:
        """One retry pass: submit pending commits, deliver payloads, answer verified incoming payments."""
        with self._store.transaction() as tx:
            created = [p.payment_id for p in tx.payments(LocalStatus.CREATED)]
            received = [p.payment_id for p in tx.payments(LocalStatus.RECEIVED)]
        # Concurrently: ChainClient pipelines submissions, so these can share blocks.
        await asyncio.gather(*(self._submit_commit(pid) for pid in created))
        await self._deliver()
        await asyncio.gather(*(self._answer(pid) for pid in received))

    async def run(self) -> None:
        """Forever: finish whatever is unfinished (after a crash, after a network error, ...)."""
        while True:
            self._wake.clear()  # cleared before the pass, so a commit landing during it triggers the next
            try:
                await self.reconcile_once()
            except Exception:
                log.exception("reconcile pass failed; retrying")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), RECONCILE_INTERVAL)

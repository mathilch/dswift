"""Client for one CometBFT node's RPC: latest height, app queries, blocks with their results, and
broadcasting. Everything that talks to a node uses it (the bank's chain client and watcher, the CLI,
the load generator), so CometBFT's JSON is parsed in this one place."""
import base64
import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Self

import httpx

from dswift.chain.state import (
    AuditRoot,
    Bank,
    Payment,
    audit_from_json,
    bank_from_json,
    payment_from_json,
)
from dswift.core.jsonpath import get, get_list, get_str
from dswift.core.tx import SignedTx, TxDecodeError, decode_tx


class ChainError(Exception):
    """The node is unreachable, answered with an error, or sent something unexpected."""


@dataclass(frozen=True)
class TxResult:
    """What became of a submitted tx."""
    ok: bool
    code: int | None    # the app's result code (see chain.rules.Code); None if the tx never got a verdict
    height: int | None  # block the tx landed in, if it got that far
    log: str


@dataclass(frozen=True)
class BlockTx:
    """One tx of a block, with the app's verdict on it."""
    hash: bytes          # SHA-256 of the raw tx: CometBFT's tx hash
    tx: SignedTx | None  # None if the bytes don't decode (the app rejected it as MALFORMED)
    code: int            # 0: executed; anything else: rejected, changed nothing (see chain.rules.Code)
    log: str


@dataclass(frozen=True)
class Block:
    height: int
    time: float                 # BFT time in the header (unix seconds): when block height-1 was committed
    txs: tuple[BlockTx, ...]    # in block order
    expired: tuple[bytes, ...]  # payments that expired at the end of this block (payment_expired events)

    def executed(self) -> list[SignedTx]:
        """The txs that executed (code 0); rejected ones changed nothing on-chain."""
        return [t.tx for t in self.txs if t.code == 0 and t.tx is not None]


def _parse[T](what: str, parse: Callable[[], T]) -> T:
    """Run a parser over node output; any ValueError (JsonError, bad hex, ...) becomes a ChainError."""
    try:
        return parse()
    except ValueError as e:
        raise ChainError(f"unexpected {what} from the node: {e}") from e


def _list(data: object, *path: str) -> list[object]:
    """A list that CometBFT sends as null when it is empty."""
    return [] if get(data, *path) is None else get_list(data, *path)


def _time(text: str) -> float:
    """CometBFT's RFC 3339 time with nanoseconds -> unix seconds (Python's parser stops at micro)."""
    main, _, fraction = text.removesuffix("Z").partition(".")
    return datetime.fromisoformat(main).replace(tzinfo=UTC).timestamp() + (float("0." + fraction) if fraction else 0)


def _block_tx(raw: object, result: object) -> BlockTx:
    data = base64.b64decode(get_str(raw))
    try:
        tx: SignedTx | None = decode_tx(data)
    except TxDecodeError:
        tx = None
    code = get(result, "code")  # CometBFT's JSON omits a zero code
    return BlockTx(hashlib.sha256(data).digest(), tx, code if isinstance(code, int) else 0,
                   str(get(result, "log") or ""))


def _block(height: int, block: object, results: object) -> Block:
    raw_txs, tx_results = _list(block, "block", "data", "txs"), _list(results, "txs_results")
    if len(raw_txs) != len(tx_results):
        raise ChainError(f"block {height}: results incomplete")
    expired = tuple(bytes.fromhex(get_str(attribute, "value"))
                    for event in _list(results, "finalize_block_events") if get(event, "type") == "payment_expired"
                    for attribute in _list(event, "attributes") if get(attribute, "key") == "payment_id")
    return Block(height, _time(get_str(block, "block", "header", "time")),
                 tuple(_block_tx(raw, result) for raw, result in zip(raw_txs, tx_results, strict=True)), expired)


class NodeClient:
    def __init__(self, url: str, *, timeout: float = 30, transport: httpx.AsyncBaseTransport | None = None) -> None:
        """One HTTP connection pool to the node at `url` (tests pass a fake `transport`)."""
        self._http = httpx.AsyncClient(base_url=url, timeout=timeout, transport=transport)

    async def aclose(self) -> None:
        """Close the connections (on shutdown)."""
        await self._http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def _call(self, method: str, **params: str | int) -> object:
        """One RPC call: the whole JSON response. ChainError if the node can't be reached."""
        try:
            body: object = (await self._http.get(f"/{method}", params=params)).json()
        except (httpx.HTTPError, ValueError) as e:  # ValueError: not JSON
            raise ChainError(f"{method}: {e!r}") from e
        return body

    async def _result(self, method: str, **params: str | int) -> object:
        """The `result` of an RPC call. ChainError if the node answered with an error instead."""
        body = await self._call(method, **params)
        result = get(body, "result")
        if result is None:
            raise ChainError(f"{method}: {get(body, 'error')}")
        return result

    async def latest_height(self) -> int:
        """Height of the newest block the node has stored."""
        status = await self._result("status")
        return _parse("status", lambda: int(get_str(status, "sync_info", "latest_block_height")))

    async def query(self, path: str) -> object | None:
        """An app query (see chain.abci.App.query): the decoded JSON value, or None if the app has
        nothing at `path`."""
        response = get(await self._result("abci_query", path=f'"{path}"'), "response")
        if get(response, "code") not in (0, None):  # CometBFT's JSON omits a zero code
            return None
        return _parse(f"query {path}", lambda: json.loads(base64.b64decode(get_str(response, "value"))))

    async def bank(self, bank_id: str) -> Bank:
        """A member bank's settlement balance, nonce and keys."""
        data = await self.query(f"/bank/{bank_id}")
        if data is None:
            raise ChainError(f"unknown bank {bank_id!r}")
        return _parse("bank", lambda: bank_from_json(data))

    async def payment(self, payment_id: bytes) -> Payment | None:
        """A private payment's on-chain record, or None if it isn't committed (yet)."""
        data = await self.query(f"/payment/{payment_id.hex()}")
        return None if data is None else _parse("payment", lambda: payment_from_json(data))

    async def audit(self, bank_id: str) -> AuditRoot | None:
        """A bank's latest audit root, or None if it hasn't posted one."""
        data = await self.query(f"/audit/{bank_id}")
        return None if data is None else _parse("audit root", lambda: audit_from_json(data))

    async def block(self, height: int) -> Block:
        """Block `height` with every tx's result. ChainError until both are available: /status
        counts a block once it is stored, but its results are saved only after it executes, and
        treating the missing part as empty would lose the block's effects."""
        block = await self._result("block", height=height)
        results = await self._result("block_results", height=height)
        return _parse(f"block {height}", lambda: _block(height, block, results))

    async def broadcast(self, tx: bytes) -> TxResult | None:
        """Hand a tx to the node's mempool (broadcast_tx_sync: CheckTx only). None if it is in the
        mempool now, or already was (the same bytes were sent before); otherwise why not."""
        body = await self._call("broadcast_tx_sync", tx="0x" + tx.hex())
        error = get(body, "error")
        if error is not None:
            if "already exists in cache" in str(get(error, "data")):
                return None
            return TxResult(ok=False, code=None, height=None, log=f"rpc error: {error}")  # e.g. mempool full
        code = get(body, "result", "code")
        if code in (0, None):
            return None
        return TxResult(ok=False, code=code if isinstance(code, int) else None, height=None,
                        log=str(get(body, "result", "log")))

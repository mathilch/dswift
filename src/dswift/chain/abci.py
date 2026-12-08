"""dswift ABCI 2.0 app over CometBFT's socket protocol. ABCI glue only; rules live in rules.py.

How CometBFT drives the app:
  startup:     Info (how far are you?) -> InitChain once, at genesis -> replay of missing blocks
  mempool:     CheckTx for every incoming tx (a cheap filter)
  each block:  PrepareProposal (proposer) / ProcessProposal (everyone)
               -> FinalizeBlock (execute the decided block) -> Commit (make it the committed state)
  any time:    Query (read-only lookups for clients)
"""
import argparse
import asyncio
import json

from dswift.chain import rules
from dswift.chain.state import (
    EMPTY,
    Payment,
    audit_to_json,
    bank_to_json,
    from_genesis,
    payment_to_json,
)
from tendermint.abci import types_pb2 as abci

HOST = "127.0.0.1"  # CometBFT connects from the same machine


# ---------- wire format: messages are prefixed with their length as an unsigned varint ----------

async def read_uvarint(reader: asyncio.StreamReader) -> int:
    """Read one unsigned varint: 7 bits per byte, high bit set means 'more bytes follow'."""
    result = 0
    shift = 0
    while True:
        byte = (await reader.readexactly(1))[0]
        result |= (byte & 0x7F) << shift
        if byte < 0x80:
            return result
        shift += 7


def encode_uvarint(n: int) -> bytes:
    """Encode n as an unsigned varint."""
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


# ---------- ABCI application ----------

class App:
    def __init__(self) -> None:
        """Committed state, plus the pending result of the block being finalized. The real starting
        state arrives in InitChain.
        """
        self.state = EMPTY  # replaced by InitChain from genesis
        self.height = 0
        self.app_hash = b""
        # Result of FinalizeBlock, applied on Commit.
        self.pending_state = self.state
        self.pending_height = 0
        self.pending_hash = b""

    def handle(self, req: abci.Request) -> abci.Response:
        """Dispatch one request to its handler and wrap the result in a Response."""
        match req.WhichOneof("value"):
            case "echo":
                return abci.Response(echo=abci.ResponseEcho(message=req.echo.message))
            case "flush":
                return abci.Response(flush=abci.ResponseFlush())
            case "info":
                return abci.Response(info=self.info())
            case "init_chain":
                return abci.Response(init_chain=self.init_chain(req.init_chain))
            case "check_tx":
                return abci.Response(check_tx=self.check_tx(req.check_tx))
            case "prepare_proposal":
                # Proposer: pass txs through unchanged (like the kvstore example).
                return abci.Response(
                    prepare_proposal=abci.ResponsePrepareProposal(txs=list(req.prepare_proposal.txs))
                )
            case "process_proposal":
                return abci.Response(
                    process_proposal=abci.ResponseProcessProposal(status=abci.ResponseProcessProposal.ACCEPT)
                )
            case "finalize_block":
                return abci.Response(finalize_block=self.finalize_block(req.finalize_block))
            case "commit":
                return abci.Response(commit=self.commit())
            case "query":
                return abci.Response(query=self.query(req.query))
            case other:
                # Snapshots and vote extensions are off by default, so these shouldn't arrive.
                return abci.Response(exception=abci.ResponseException(error=f"unsupported request: {other}"))

    def info(self) -> abci.ResponseInfo:
        """CometBFT asks on startup how far we are, then replays any blocks we're missing."""
        return abci.ResponseInfo(
            data="dswift", version="0.1.0",
            last_block_height=self.height, last_block_app_hash=self.app_hash,
        )

    def init_chain(self, req: abci.RequestInitChain) -> abci.ResponseInitChain:
        """Called once, at genesis: load the member banks and scheme parameters from genesis.json."""
        self.state = from_genesis(req.app_state_bytes)
        self.pending_state = self.state
        # Empty app_hash: genesis.json's app_hash ("") stays the initial one.
        return abci.ResponseInitChain()

    def check_tx(self, req: abci.RequestCheckTx) -> abci.ResponseCheckTx:
        """Mempool gate: should this tx be considered for a block at all? Cheap checks against
        committed state; FinalizeBlock decides for real.
        """
        rejected = rules.check_tx(req.tx, self.state)
        if rejected is None:
            return abci.ResponseCheckTx(code=int(rules.Code.OK))
        return abci.ResponseCheckTx(code=int(rejected.code), log=rejected.log)

    def finalize_block(self, req: abci.RequestFinalizeBlock) -> abci.ResponseFinalizeBlock:
        """A block was decided: execute its txs in order, then expire overdue payments.
        Returns each tx's result, the expiry events and the new app hash. Nothing is final until Commit.
        """
        state = self.state
        results: list[abci.ExecTxResult] = []
        for raw in req.txs:
            state, rejected = rules.deliver_tx(raw, state, req.height)
            if rejected is None:
                results.append(abci.ExecTxResult(code=int(rules.Code.OK)))
            else:
                results.append(abci.ExecTxResult(code=int(rejected.code), log=rejected.log))
        # After the txs: unanswered payments past their deadline expire. Senders learn via events.
        state, expired = rules.expire_payments(state, req.height)
        events = [
            abci.Event(type="payment_expired",
                       attributes=[abci.EventAttribute(key="payment_id", value=pid.hex(), index=True)])
            for pid in expired
        ]
        self.pending_state = state
        self.pending_height = req.height
        self.pending_hash = state.app_hash()
        return abci.ResponseFinalizeBlock(tx_results=results, events=events, app_hash=self.pending_hash)

    def commit(self) -> abci.ResponseCommit:
        """Make the finalized block's state the committed state."""
        self.state = self.pending_state
        self.height = self.pending_height
        self.app_hash = self.pending_hash
        return abci.ResponseCommit()

    def query(self, req: abci.RequestQuery) -> abci.ResponseQuery:
        """Read-only lookups for clients, answered from committed state as JSON (the shapes are
        state.*_to_json): /bank/<id>, /audit/<bank id> (latest audit root), /payment/<hex id>."""
        kind, _, key = req.path.removeprefix("/").partition("/")
        value: dict[str, object] | None = None
        match kind:
            case "bank":
                bank = self.state.banks.get(key)
                value = bank_to_json(bank) if bank is not None else None
            case "audit":
                audit = self.state.audits.get(key)
                value = audit_to_json(audit) if audit is not None else None
            case "payment":
                payment = self._payment(key)
                value = payment_to_json(payment) if payment is not None else None
            case _:
                pass
        if value is None:
            return abci.ResponseQuery(code=1, log=f"not found: {req.path}", height=self.height)
        return abci.ResponseQuery(code=0, value=json.dumps(value).encode(), height=self.height)

    def _payment(self, hex_id: str) -> Payment | None:
        """A payment by its hex ID; None if unknown or not hex."""
        try:
            return self.state.payments.get(bytes.fromhex(hex_id))
        except ValueError:
            return None


# ---------- server ----------

async def serve_connection(app: App, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Serve one of CometBFT's connections: read request, write response, repeat."""
    try:
        while True:
            length = await read_uvarint(reader)
            req = abci.Request.FromString(await reader.readexactly(length))
            resp = app.handle(req).SerializeToString()
            writer.write(encode_uvarint(len(resp)) + resp)
            if req.WhichOneof("value") == "flush":
                await writer.drain()  # Flush = push all buffered responses to CometBFT now
    except asyncio.IncompleteReadError:
        pass  # CometBFT closed the connection
    finally:
        writer.close()


async def serve(port: int) -> None:
    """Listen for CometBFT's connections on `port` and serve them forever."""
    app = App()
    # One event loop thread: handlers never run at the same time, so the state needs no locks.
    server = await asyncio.start_server(lambda r, w: serve_connection(app, r, w), HOST, port)
    print(f"dswift ABCI app listening on {HOST}:{port}")
    async with server:
        await server.serve_forever()


def main() -> None:
    """Command line entry point (dswift-app)."""
    parser = argparse.ArgumentParser(description="dswift ABCI app")
    parser.add_argument("--port", type=int, required=True, help="port CometBFT connects to")
    port: int = parser.parse_args().port  # typed local: argparse attributes are untyped
    asyncio.run(serve(port))


if __name__ == "__main__":
    main()

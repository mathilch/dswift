"""Minimal dswift ABCI 2.0 app over CometBFT's socket protocol. Transactions look like b"key=value"."""

import asyncio
import hashlib

from tendermint.abci import types_pb2 as abci

HOST = "127.0.0.1"
PORT = 26658
OK = 0
BAD_TX = 1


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


# ---------- application logic ----------


def parse_tx(tx: bytes) -> tuple[bytes, bytes] | None:
    """Split b"key=value" into (key, value); None if malformed."""
    key, sep, value = tx.partition(b"=")
    if not sep or not key:
        return None
    return key, value


def state_hash(state: dict[bytes, bytes]) -> bytes:
    """Deterministic hash of the whole state (placeholder; the Merkle sum tree replaces this)."""
    h = hashlib.sha256()
    for key in sorted(state):
        value = state[key]
        # Length prefixes so (b"ab", b"c") and (b"a", b"bc") hash differently.
        h.update(
            len(key).to_bytes(4, "big") + key + len(value).to_bytes(4, "big") + value
        )
    return h.digest()


class App:
    def __init__(self) -> None:
        self.state: dict[bytes, bytes] = {}  # committed state
        self.height: int = 0
        self.app_hash: bytes = b""
        # Result of FinalizeBlock, applied on Commit.
        self.pending_state: dict[bytes, bytes] = {}
        self.pending_height: int = 0
        self.pending_hash: bytes = b""

    def handle(self, req: abci.Request) -> abci.Response:
        """Dispatch one request to its handler and wrap the result in a Response."""
        match req.WhichOneof("value"):
            case "echo":
                return abci.Response(echo=abci.ResponseEcho(message=req.echo.message))
            case "flush":
                return abci.Response(flush=abci.ResponseFlush())
            case "info":
                return abci.Response(info=self.info(req.info))
            case "init_chain":
                return abci.Response(init_chain=abci.ResponseInitChain())
            case "check_tx":
                return abci.Response(check_tx=self.check_tx(req.check_tx))
            case "prepare_proposal":
                # Proposer: pass txs through unchanged (like the kvstore example).
                return abci.Response(
                    prepare_proposal=abci.ResponsePrepareProposal(
                        txs=list(req.prepare_proposal.txs)
                    )
                )
            case "process_proposal":
                # Every validator: accept or reject the proposed block.
                return abci.Response(
                    process_proposal=abci.ResponseProcessProposal(
                        status=abci.ResponseProcessProposal.ACCEPT
                    )
                )
            case "finalize_block":
                return abci.Response(
                    finalize_block=self.finalize_block(req.finalize_block)
                )
            case "commit":
                return abci.Response(commit=self.commit())
            case "query":
                return abci.Response(query=self.query(req.query))
            case other:
                # Snapshots and vote extensions are off by default, so these shouldn't arrive.
                return abci.Response(
                    exception=abci.ResponseException(
                        error=f"unsupported request: {other}"
                    )
                )

    def info(self, req: abci.RequestInfo) -> abci.ResponseInfo:
        # CometBFT compares this to its own block store and replays missing blocks.
        return abci.ResponseInfo(
            data="dswift",
            version="0.1.0",
            last_block_height=self.height,
            last_block_app_hash=self.app_hash,
        )

    def check_tx(self, req: abci.RequestCheckTx) -> abci.ResponseCheckTx:
        # Mempool admission: cheap validity check only, no state change.
        return abci.ResponseCheckTx(code=OK if parse_tx(req.tx) else BAD_TX)

    def finalize_block(
        self, req: abci.RequestFinalizeBlock
    ) -> abci.ResponseFinalizeBlock:
        # Execute the decided block on a copy; nothing is committed until Commit.
        new_state = dict(self.state)
        results: list[abci.ExecTxResult] = []
        for tx in req.txs:
            kv = parse_tx(tx)
            if kv is None:
                results.append(abci.ExecTxResult(code=BAD_TX, log="expected key=value"))
                continue
            new_state[kv[0]] = kv[1]
            results.append(abci.ExecTxResult(code=OK))
        self.pending_state = new_state
        self.pending_height = req.height
        self.pending_hash = state_hash(new_state)
        return abci.ResponseFinalizeBlock(
            tx_results=results, app_hash=self.pending_hash
        )

    def commit(self) -> abci.ResponseCommit:
        self.state = self.pending_state
        self.height = self.pending_height
        self.app_hash = self.pending_hash
        return abci.ResponseCommit()

    def query(self, req: abci.RequestQuery) -> abci.ResponseQuery:
        value = self.state.get(req.data)
        if value is None:
            return abci.ResponseQuery(
                code=1, log="not found", key=req.data, height=self.height
            )
        return abci.ResponseQuery(
            code=OK, key=req.data, value=value, height=self.height
        )


# ---------- server ----------


async def serve_connection(
    app: App, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """Serve one of CometBFT's connections: read request, write response, repeat."""
    try:
        while True:
            length = await read_uvarint(reader)
            req = abci.Request.FromString(await reader.readexactly(length))
            resp = app.handle(req).SerializeToString()
            writer.write(encode_uvarint(len(resp)) + resp)
            if req.WhichOneof("value") == "flush":
                await (
                    writer.drain()
                )  # Flush = push all buffered responses to CometBFT now
    except asyncio.IncompleteReadError:
        pass  # CometBFT closed the connection
    finally:
        writer.close()


async def main() -> None:
    app = App()
    # One event loop thread: handlers never run at the same time, so the state needs no locks.
    server = await asyncio.start_server(
        lambda r, w: serve_connection(app, r, w), HOST, PORT
    )
    print(f"dswift ABCI app listening on {HOST}:{PORT}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())

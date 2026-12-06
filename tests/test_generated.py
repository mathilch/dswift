"""The generated protobuf code must import. A stripped import (e.g. by a linter's autofix)
breaks the ABCI app at startup, and nothing else in the test suite imports tendermint."""
from dswiftpb import tx_pb2
from tendermint.abci import types_pb2


def test_cometbft_protos_load() -> None:
    assert types_pb2.Request.DESCRIPTOR.full_name == "tendermint.abci.Request"


def test_dswift_protos_load() -> None:
    assert tx_pb2.Tx.DESCRIPTOR.full_name == "dswiftpb.Tx"

"""Typed JSON access, and the JSON views of chain state that the app serves and clients parse."""
import json
import uuid

import pytest

from dswift.chain.abci import App
from dswift.chain.state import (
    AuditRoot,
    Bank,
    Params,
    Payment,
    PaymentStatus,
    State,
    audit_from_json,
    audit_to_json,
    bank_from_json,
    bank_to_json,
    payment_from_json,
    payment_to_json,
)
from dswift.core.jsonpath import JsonError, get, get_hex, get_int, get_str
from tendermint.abci import types_pb2 as abci

BANK = Bank("BANKA", bytes(32), bytes(range(32)), balance=5, nonce=7)
PAYMENT = Payment(uuid.uuid4().bytes, "BANKA", "BANKB", bytes(32), 3, PaymentStatus.ACCEPTED)
AUDIT = AuditRoot("BANKA", 9, bytes(32), bytes(range(32)), 100, bytes(32))


def over_the_wire(data: dict[str, object]) -> object:
    return json.loads(json.dumps(data))


def test_getters_walk_paths_and_check_types() -> None:
    data: object = json.loads('{"a": {"s": "x", "n": 3, "t": true, "h": "00ff"}}')
    assert get_str(data, "a", "s") == "x"
    assert get_int(data, "a", "n") == 3
    assert get_hex(data, "a", "h") == b"\x00\xff"
    assert get(data, "a", "missing", "deeper") is None
    with pytest.raises(JsonError, match="a.t"):
        get_int(data, "a", "t")  # a bool is not an int
    with pytest.raises(JsonError, match="a.s"):
        get_hex(data, "a", "s")  # not hex
    with pytest.raises(JsonError):
        get_str(data, "a", "missing")


def test_state_views_round_trip() -> None:
    assert bank_from_json(over_the_wire(bank_to_json(BANK))) == BANK
    assert payment_from_json(over_the_wire(payment_to_json(PAYMENT))) == PAYMENT
    assert audit_from_json(over_the_wire(audit_to_json(AUDIT))) == AUDIT


def test_app_query_serves_what_clients_parse() -> None:
    app = App()
    app.state = State(Params(payment_expiry_blocks=5), {"BANKA": BANK}, {PAYMENT.payment_id: PAYMENT},
                      {"BANKA": AUDIT})

    def query(path: str) -> abci.ResponseQuery:
        return app.query(abci.RequestQuery(path=path))

    assert bank_from_json(json.loads(query("/bank/BANKA").value)) == BANK
    assert payment_from_json(json.loads(query(f"/payment/{PAYMENT.payment_id.hex()}").value)) == PAYMENT
    assert audit_from_json(json.loads(query("/audit/BANKA").value)) == AUDIT
    for missing in ("/bank/BANKZ", "/payment/00", "/payment/not-hex", "/audit/BANKB", "/nonsense"):
        assert query(missing).code != 0, missing

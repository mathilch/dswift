"""Unit tests for the pacs.008 subset: round trip, determinism, validation, hostile XML."""
import uuid
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from dswift.core import pacs008
from dswift.core.pacs008 import CreditTransfer, Pacs008Error

SAMPLE = CreditTransfer(
    msg_id="BANKA-MSG-0001",
    created=datetime(2026, 12, 6, 14, 0, 0, tzinfo=UTC),
    uetr=uuid.uuid4(),
    end_to_end_id="INV-42",
    amount=2500,
    currency="EUR",
    debtor_name="Alice",
    debtor_account="BANKA-0001",
    debtor_bank="BANKA",
    creditor_name="Bob",
    creditor_account="BANKB-0001",
    creditor_bank="BANKB",
    remittance_info="Invoice 42",
)
XML = pacs008.build(SAMPLE)


def test_round_trip() -> None:
    assert pacs008.parse(XML) == SAMPLE


def test_build_is_deterministic() -> None:
    # The on-chain commitment hashes these bytes, so building twice must give the same bytes.
    assert pacs008.build(SAMPLE) == XML


def test_payment_id_is_uetr() -> None:
    assert SAMPLE.payment_id == SAMPLE.uetr.bytes
    assert len(SAMPLE.payment_id) == 16


def test_small_amount_formatting() -> None:
    assert b">0.05<" in pacs008.build(replace(SAMPLE, amount=5))


def test_special_characters_round_trip() -> None:
    tricky = replace(SAMPLE, debtor_name="A & B <Ltd>")
    assert pacs008.parse(pacs008.build(tricky)).debtor_name == "A & B <Ltd>"


def test_build_rejects_invalid_currency() -> None:
    with pytest.raises(Pacs008Error):
        pacs008.build(replace(SAMPLE, currency="euro"))


@pytest.mark.parametrize("amount", [b">25.005<", b">0.00<", b">-1.00<", b">1e3<"])
def test_rejects_bad_amounts(amount: bytes) -> None:
    with pytest.raises(Pacs008Error):
        pacs008.parse(XML.replace(b">25.00<", amount))


def test_rejects_missing_uetr() -> None:
    with pytest.raises(Pacs008Error):
        pacs008.parse(XML.replace(f"<UETR>{SAMPLE.uetr}</UETR>".encode(), b""))


def test_rejects_wrong_document() -> None:
    with pytest.raises(Pacs008Error):
        pacs008.parse(b'<Document xmlns="urn:something:else"/>')


def test_rejects_entity_expansion() -> None:
    # "Billion laughs": nested entities that expand exponentially.
    bomb = (b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaa">'
            b'<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><Document>&b;</Document>')
    with pytest.raises(Pacs008Error):
        pacs008.parse(bomb)


def test_rejects_external_entity() -> None:
    xxe = b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]><Document>&x;</Document>'
    with pytest.raises(Pacs008Error):
        pacs008.parse(xxe)


def test_rejects_oversized_payload() -> None:
    with pytest.raises(Pacs008Error):
        pacs008.parse(b" " * (pacs008.MAX_PAYLOAD_BYTES + 1))

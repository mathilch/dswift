"""Unit tests for payload commitments and encryption."""
import uuid

import pytest

from dswift.core import crypto, keys
from dswift.core.crypto import DecryptionError

RECEIVER = keys.generate("BANKB")
OTHER = keys.generate("BANKC")
PID = uuid.uuid4().bytes
PAYLOAD = b"<Document>pacs.008 placeholder</Document>"


# ---------- commitments ----------

def test_commitment_round_trip() -> None:
    salt = crypto.new_salt()
    assert crypto.verify_commitment(crypto.commit(salt, PAYLOAD), salt, PAYLOAD)


def test_commitment_rejects_changed_payload() -> None:
    salt = crypto.new_salt()
    assert not crypto.verify_commitment(crypto.commit(salt, PAYLOAD), salt, PAYLOAD + b" ")


def test_commitment_rejects_changed_salt() -> None:
    salt = crypto.new_salt()
    assert not crypto.verify_commitment(crypto.commit(salt, PAYLOAD), crypto.new_salt(), PAYLOAD)


def test_salt_hides_identical_payloads() -> None:
    # Same payment twice: different salts give unlinkable commitments.
    assert crypto.commit(crypto.new_salt(), PAYLOAD) != crypto.commit(crypto.new_salt(), PAYLOAD)


def test_commit_rejects_short_salt() -> None:
    with pytest.raises(ValueError):
        crypto.commit(b"short", PAYLOAD)


# ---------- sealing ----------

def sealed_for_receiver(salt: bytes) -> bytes:
    return crypto.seal_payload(RECEIVER.enc_pubkey, PID, salt, PAYLOAD)


def test_seal_open_round_trip() -> None:
    salt = crypto.new_salt()
    opened = crypto.open_payload(RECEIVER.enc_key, PID, sealed_for_receiver(salt))
    assert opened.salt == salt
    assert opened.payload == PAYLOAD


def test_full_flow_commit_then_verify() -> None:
    # Sender commits on-chain and seals off-chain; receiver opens and checks against the chain.
    salt = crypto.new_salt()
    on_chain = crypto.commit(salt, PAYLOAD)
    opened = crypto.open_payload(RECEIVER.enc_key, PID, sealed_for_receiver(salt))
    assert crypto.verify_commitment(on_chain, opened.salt, opened.payload)


def test_other_bank_cannot_open() -> None:
    with pytest.raises(DecryptionError):
        crypto.open_payload(OTHER.enc_key, PID, sealed_for_receiver(crypto.new_salt()))


def test_wrong_payment_id_fails() -> None:
    with pytest.raises(DecryptionError):
        crypto.open_payload(RECEIVER.enc_key, uuid.uuid4().bytes, sealed_for_receiver(crypto.new_salt()))


@pytest.mark.parametrize("position", [0, 40, 50, -1])  # one-time pubkey, nonce, ciphertext, auth tag
def test_tampering_fails(position: int) -> None:
    sealed = bytearray(sealed_for_receiver(crypto.new_salt()))
    sealed[position] ^= 0x01
    with pytest.raises(DecryptionError):
        crypto.open_payload(RECEIVER.enc_key, PID, bytes(sealed))


def test_truncated_fails() -> None:
    with pytest.raises(DecryptionError):
        crypto.open_payload(RECEIVER.enc_key, PID, sealed_for_receiver(crypto.new_salt())[:20])


def test_sealing_is_randomized() -> None:
    salt = crypto.new_salt()
    assert sealed_for_receiver(salt) != sealed_for_receiver(salt)  # fresh one-time key each time

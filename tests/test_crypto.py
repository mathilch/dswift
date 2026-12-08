"""Unit tests for payload commitments, encryption and key files."""
from pathlib import Path

import pytest

from dswift.core import crypto, keys
from dswift.core.crypto import DecryptionError

RECEIVER = keys.generate("BANKB")
OTHER = keys.generate("BANKC")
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


# ---------- sealing (libsodium sealed box) ----------

def sealed_for_receiver(salt: bytes) -> bytes:
    return crypto.seal_payload(RECEIVER.enc_pubkey, salt, PAYLOAD)


def test_seal_open_round_trip() -> None:
    salt = crypto.new_salt()
    opened = crypto.open_payload(RECEIVER.enc_key, sealed_for_receiver(salt))
    assert opened.salt == salt
    assert opened.payload == PAYLOAD


def test_full_flow_commit_then_verify() -> None:
    # Sender commits on-chain and seals off-chain; receiver opens and checks against the chain.
    salt = crypto.new_salt()
    on_chain = crypto.commit(salt, PAYLOAD)
    opened = crypto.open_payload(RECEIVER.enc_key, sealed_for_receiver(salt))
    assert crypto.verify_commitment(on_chain, opened.salt, opened.payload)


def test_other_bank_cannot_open() -> None:
    with pytest.raises(DecryptionError):
        crypto.open_payload(OTHER.enc_key, sealed_for_receiver(crypto.new_salt()))


@pytest.mark.parametrize("position", [0, 40, 60, -1])  # one-time pubkey, auth tag, ciphertext, last byte
def test_tampering_fails(position: int) -> None:
    sealed = bytearray(sealed_for_receiver(crypto.new_salt()))
    sealed[position] ^= 0x01
    with pytest.raises(DecryptionError):
        crypto.open_payload(RECEIVER.enc_key, bytes(sealed))


def test_truncated_fails() -> None:
    with pytest.raises(DecryptionError):
        crypto.open_payload(RECEIVER.enc_key, sealed_for_receiver(crypto.new_salt())[:20])


def test_sealing_is_randomized() -> None:
    salt = crypto.new_salt()
    assert sealed_for_receiver(salt) != sealed_for_receiver(salt)  # fresh one-time key each time


def test_overhead_is_48_bytes() -> None:
    # one-time public key (32) + authentication tag (16), around salt + payload
    assert len(sealed_for_receiver(crypto.new_salt())) == crypto.SALT_LEN + len(PAYLOAD) + 48


def test_key_file_round_trip(tmp_path: Path) -> None:
    loaded = keys.load(keys.save(RECEIVER, tmp_path))
    assert (loaded.sign_pubkey, loaded.enc_pubkey) == (RECEIVER.sign_pubkey, RECEIVER.enc_pubkey)
    assert loaded.sign(PAYLOAD) == RECEIVER.sign(PAYLOAD)  # Ed25519 is deterministic

"""Payload cryptography: salted commitments, and encryption for exactly one receiving bank.

Commitment (goes on-chain in PaymentCommit):
    commitment = SHA-256(salt || payload), with a fresh 32-byte random salt.
    The salt hides the payload (without it, low-entropy fields like amount and bank could be
    brute-forced from the hash); the hash binds the sender to exactly this payload.

Encryption (sent off-chain, bank to bank): libsodium's sealed box (crypto_box_seal), standard
public-key encryption to one receiver. For every message libsodium makes a one-time X25519 key
pair, combines it with the receiver's public key (from genesis) into a shared key, and encrypts
with XSalsa20-Poly1305. Only the receiver's private key opens it, and any modified byte is
rejected. Overhead: 48 bytes (the one-time public key and a 16-byte authentication tag).

What this does NOT give, and where it comes from instead:
  - who sent it (anyone can encrypt to a public key): the receiver only accepts a payload whose
    hash matches a PaymentCommit that the sender signed on-chain
  - which payment it belongs to (the box isn't tied to a payment ID): the receiver checks that
    the UETR inside the pacs.008 equals the payment ID it was delivered under
"""
import hashlib
import hmac
import os
from dataclasses import dataclass

from nacl.exceptions import CryptoError
from nacl.public import PrivateKey, PublicKey, SealedBox

SALT_LEN = 32


class DecryptionError(Exception):
    """A sealed payload could not be opened: wrong key, truncated or tampered."""


# ---------- commitments ----------

def new_salt() -> bytes:
    """A fresh random salt for one payment."""
    return os.urandom(SALT_LEN)


def commit(salt: bytes, payload: bytes) -> bytes:
    """SHA-256(salt || payload). The salt has a fixed length, so the split is unambiguous."""
    if len(salt) != SALT_LEN:
        raise ValueError(f"salt must be {SALT_LEN} bytes")
    return hashlib.sha256(salt + payload).digest()


def verify_commitment(commitment: bytes, salt: bytes, payload: bytes) -> bool:
    """True if (salt, payload) is what `commitment` commits to. Constant-time comparison."""
    if len(salt) != SALT_LEN:
        return False
    return hmac.compare_digest(commit(salt, payload), commitment)


# ---------- the payment payload: salt + pacs.008 bytes, sealed for the receiving bank ----------

@dataclass(frozen=True)
class OpenedPayload:
    salt: bytes
    payload: bytes  # the pacs.008 XML, exactly as the sender committed to it


def seal_payload(receiver_pubkey: bytes, salt: bytes, payload: bytes) -> bytes:
    """What the sender ships off-chain: salt and payload, readable only by the receiver."""
    if len(salt) != SALT_LEN:
        raise ValueError(f"salt must be {SALT_LEN} bytes")
    return SealedBox(PublicKey(receiver_pubkey)).encrypt(salt + payload)


def open_payload(receiver_key: PrivateKey, sealed: bytes) -> OpenedPayload:
    """The receiver's side of seal_payload(). Check the result with verify_commitment() next."""
    try:
        plaintext = SealedBox(receiver_key).decrypt(sealed)
    except CryptoError as e:  # wrong key, tampered, or too short to be a sealed box
        raise DecryptionError("cannot open sealed payload") from e
    if len(plaintext) < SALT_LEN:
        raise DecryptionError("plaintext shorter than a salt")
    return OpenedPayload(salt=plaintext[:SALT_LEN], payload=plaintext[SALT_LEN:])

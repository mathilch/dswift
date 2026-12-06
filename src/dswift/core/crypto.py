"""Payload cryptography: salted commitments, and encryption for exactly one receiving bank.

Commitment (goes on-chain in PaymentCommit):
    commitment = SHA-256(salt || payload), with a fresh 32-byte random salt.
    The salt hides the payload (without it, low-entropy fields like amount and bank could be
    brute-forced from the hash); the hash binds the sender to exactly this payload.

Encryption (sent off-chain, bank to bank), ECIES-style:
    1. the sender makes a one-time X25519 key pair for this message
    2. shared secret = X25519(one-time private key, receiver's public key from genesis)
    3. key = HKDF-SHA256(shared secret), bound to both public keys
    4. sealed = AES-256-GCM(key, plaintext), with the payment ID as associated data
    Only the receiver's private key recovers the shared secret, and GCM rejects any modified byte.
    Associated data ties a ciphertext to one payment ID, so it can't be replayed under another.

What this does NOT give: proof of who sent it (anyone can encrypt to a public key). That comes
from the chain: the receiver only accepts a payload whose hash matches a PaymentCommit that the
sender signed on-chain.
"""
import hashlib
import hmac
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SALT_LEN = 32
PUBKEY_LEN = 32  # X25519 public key
NONCE_LEN = 12   # AES-GCM nonce
KEY_LEN = 32     # AES-256
_INFO = b"dswift/payload/v1"  # domain separation: this key is only ever used for dswift payloads


class DecryptionError(Exception):
    """A sealed message could not be opened: wrong key, wrong payment ID, truncated or tampered."""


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


# ---------- encryption for one receiver ----------

def _raw_public(key: X25519PublicKey) -> bytes:
    """An X25519 public key as its 32 raw bytes."""
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _derive_key(shared: bytes, one_time_pub: bytes, receiver_pub: bytes) -> bytes:
    """HKDF-SHA256 over the shared secret, bound to both public keys of this exchange."""
    hkdf = HKDF(algorithm=hashes.SHA256(), length=KEY_LEN, salt=None,
                info=_INFO + one_time_pub + receiver_pub)
    return hkdf.derive(shared)


def seal(receiver_pubkey: bytes, plaintext: bytes, associated_data: bytes) -> bytes:
    """Encrypt for the holder of `receiver_pubkey`. Output: one-time pubkey || nonce || ciphertext."""
    receiver = X25519PublicKey.from_public_bytes(receiver_pubkey)
    one_time = X25519PrivateKey.generate()
    one_time_pub = _raw_public(one_time.public_key())
    key = _derive_key(one_time.exchange(receiver), one_time_pub, receiver_pubkey)
    nonce = os.urandom(NONCE_LEN)
    return one_time_pub + nonce + AESGCM(key).encrypt(nonce, plaintext, associated_data)


def open_sealed(receiver_key: X25519PrivateKey, sealed: bytes, associated_data: bytes) -> bytes:
    """Decrypt a message produced by seal(). Raises DecryptionError if anything is off."""
    if len(sealed) < PUBKEY_LEN + NONCE_LEN:
        raise DecryptionError("sealed message too short")
    one_time_pub = sealed[:PUBKEY_LEN]
    nonce = sealed[PUBKEY_LEN:PUBKEY_LEN + NONCE_LEN]
    ciphertext = sealed[PUBKEY_LEN + NONCE_LEN:]
    try:
        shared = receiver_key.exchange(X25519PublicKey.from_public_bytes(one_time_pub))
        key = _derive_key(shared, one_time_pub, _raw_public(receiver_key.public_key()))
        return AESGCM(key).decrypt(nonce, ciphertext, associated_data)
    except (InvalidTag, ValueError) as e:  # ValueError: invalid/low-order public key
        raise DecryptionError("cannot open sealed message") from e


# ---------- the payment payload: salt + pacs.008 bytes, sealed for the receiving bank ----------

@dataclass(frozen=True)
class OpenedPayload:
    salt: bytes
    payload: bytes  # the pacs.008 XML, exactly as the sender committed to it


def seal_payload(receiver_pubkey: bytes, payment_id: bytes, salt: bytes, payload: bytes) -> bytes:
    """What the sender ships off-chain: salt and payload, readable only by the receiver."""
    if len(salt) != SALT_LEN:
        raise ValueError(f"salt must be {SALT_LEN} bytes")
    return seal(receiver_pubkey, salt + payload, associated_data=payment_id)


def open_payload(receiver_key: X25519PrivateKey, payment_id: bytes, sealed: bytes) -> OpenedPayload:
    """The receiver's side of seal_payload(). Check the result with verify_commitment() next."""
    plaintext = open_sealed(receiver_key, sealed, associated_data=payment_id)
    if len(plaintext) < SALT_LEN:
        raise DecryptionError("plaintext shorter than a salt")
    return OpenedPayload(salt=plaintext[:SALT_LEN], payload=plaintext[SALT_LEN:])

"""Elliptic-curve arithmetic on edwards25519 (the curve behind Ed25519), via libsodium (PyNaCl).

Scalars are Python ints modulo L (the group order); points are their 32-byte encodings. libsodium
does all point arithmetic; this module only wraps it with types and edge cases (zero, identity).

Points from outside are only accepted if they are in the prime-order subgroup (point()), which rules
out small-subgroup tricks. Two generators: G, the standard base point, and H, found by hashing to the
curve, so nobody knows an x with H = x*G. That unknown relation is what makes Pedersen commitments
binding.
"""
import hashlib
import secrets

from nacl.bindings import (
    crypto_core_ed25519_add,
    crypto_core_ed25519_is_valid_point,
    crypto_core_ed25519_sub,
    crypto_scalarmult_ed25519_base_noclamp,
    crypto_scalarmult_ed25519_noclamp,
)

L = 2**252 + 27742317777372353535851937790883648493  # order of the prime-order subgroup
IDENTITY = b"\x01" + bytes(31)  # encoding of the neutral element (x=0, y=1)


class InvalidPoint(Exception):
    """Bytes that are not a valid point of the prime-order subgroup."""


# ---------- scalars ----------

def random_scalar() -> int:
    """A uniformly random non-zero scalar."""
    return secrets.randbelow(L - 1) + 1


def hash_to_scalar(*parts: bytes) -> int:
    """SHA-512 of the parts, reduced mod L (64 bytes in, so the result is uniform)."""
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little") % L


def scalar_bytes(s: int) -> bytes:
    """A scalar as 32 little-endian bytes."""
    return (s % L).to_bytes(32, "little")


def scalar_from_bytes(data: bytes) -> int:
    """Parse a canonical scalar (32 bytes, value below L). Raises ValueError otherwise."""
    if len(data) != 32:
        raise ValueError("scalar must be 32 bytes")
    value = int.from_bytes(data, "little")
    if value >= L:
        raise ValueError("scalar is not reduced mod L")
    return value


# ---------- points ----------

def point(data: bytes) -> bytes:
    """Validate a point received from outside: canonical, on the curve, in the prime-order subgroup,
    not of small order (so also not the identity)."""
    if len(data) != 32 or not crypto_core_ed25519_is_valid_point(data):
        raise InvalidPoint("not a valid point of the prime-order subgroup")
    return data


def add(p: bytes, q: bytes) -> bytes:
    """p + q."""
    if p == IDENTITY:
        return q
    if q == IDENTITY:
        return p
    return crypto_core_ed25519_add(p, q)


def sub(p: bytes, q: bytes) -> bytes:
    """p - q."""
    if q == IDENTITY:
        return p
    if p == q:
        return IDENTITY
    return crypto_core_ed25519_sub(p, q)


def mul(s: int, p: bytes) -> bytes:
    """s * p. libsodium refuses a zero scalar or the identity, so those are handled here."""
    s %= L
    if s == 0 or p == IDENTITY:
        return IDENTITY
    return crypto_scalarmult_ed25519_noclamp(scalar_bytes(s), p)


def mul_base(s: int) -> bytes:
    """s * G."""
    s %= L
    if s == 0:
        return IDENTITY
    return crypto_scalarmult_ed25519_base_noclamp(scalar_bytes(s))


def _hash_to_point(tag: bytes) -> bytes:
    """Try-and-increment: hash a counter until the 32 bytes happen to encode a valid subgroup point
    (about 1 in 16 do). Deterministic, and nobody can know the result's discrete log."""
    for counter in range(10_000):
        candidate = hashlib.sha256(tag + counter.to_bytes(4, "little")).digest()
        if crypto_core_ed25519_is_valid_point(candidate):
            return candidate
    raise RuntimeError("hash to point failed")  # practically impossible


G = mul_base(1)
H = _hash_to_point(b"dswift/pedersen/H/v1")

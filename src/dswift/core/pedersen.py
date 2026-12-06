"""Pedersen commitments and range proofs on edwards25519.

commit(v, r) = v*G + r*H, with r random.
  Hiding:   C reveals nothing about v, because r is random.
  Binding:  opening C to a different value would require knowing log_G(H), which nobody does.
  Additive: commit(a, r) + commit(b, s) = commit(a + b, r + s), so sums can be checked unopened.

Range proof: shows 0 <= v < 2^BITS without revealing v. Built the simple way:
  1. split the blinding so that bit commitments C_i = b_i*G + r_i*H add up exactly:
     sum(2^i * C_i) = v*G + r*H = C
  2. for each C_i, a Schnorr OR-proof that it hides 0 or 1: "I know log_H(C_i) OR log_H(C_i - G)",
     made non-interactive with Fiat-Shamir (the challenge is a hash of the transcript)
Size and work grow linearly with BITS: about 10 KB for 64 bits. Bulletproofs prove the same statement
in under 1 KB, but with far more complex code; this construction was chosen to keep the code checkable.
"""
from dataclasses import dataclass

from dswift.core import curve

BITS = 64
BIT_PROOF_LEN = 32 * 5  # C_i plus e0, e1, s0, s1
_TAG = b"dswift/range/v1"


class RangeProofError(Exception):
    """A range proof could not be parsed."""


def commit(value: int, blinding: int) -> bytes:
    """value*G + blinding*H. Values are taken mod L, so a negative value becomes a huge one."""
    return curve.add(curve.mul_base(value), curve.mul(blinding, curve.H))


@dataclass(frozen=True)
class BitProof:
    commitment: bytes  # C_i = b*G + r_i*H
    e0: int
    e1: int
    s0: int
    s1: int


@dataclass(frozen=True)
class RangeProof:
    bits: tuple[BitProof, ...]  # least significant bit first

    def to_bytes(self) -> bytes:
        """160 bytes per bit: C_i, then e0, e1, s0, s1 as 32-byte little-endian scalars."""
        return b"".join(
            b.commitment + b"".join(curve.scalar_bytes(x) for x in (b.e0, b.e1, b.s0, b.s1))
            for b in self.bits)

    @staticmethod
    def from_bytes(data: bytes) -> "RangeProof":
        """Parse a serialized proof. Points are validated later, in verify_range."""
        if len(data) != BITS * BIT_PROOF_LEN:
            raise RangeProofError(f"range proof must be {BITS * BIT_PROOF_LEN} bytes")
        bits: list[BitProof] = []
        try:
            for i in range(BITS):
                chunk = data[i * BIT_PROOF_LEN:(i + 1) * BIT_PROOF_LEN]
                e0, e1, s0, s1 = (curve.scalar_from_bytes(chunk[32 * k:32 * (k + 1)]) for k in range(1, 5))
                bits.append(BitProof(chunk[:32], e0, e1, s0, s1))
        except ValueError as e:
            raise RangeProofError(str(e)) from e
        return RangeProof(tuple(bits))


def _challenge(commitment: bytes, index: int, bit_commitment: bytes, a0: bytes, a1: bytes) -> int:
    """Fiat-Shamir challenge. Binds the whole commitment and the bit's position, so a bit proof
    can't be reused for another commitment or another position."""
    return curve.hash_to_scalar(_TAG, commitment, index.to_bytes(1, "little"), bit_commitment, a0, a1)


def prove_range(value: int, blinding: int) -> RangeProof:
    """Prove that commit(value, blinding) hides a value in [0, 2^BITS). Refuses values outside it:
    a negative balance has no valid proof."""
    if not 0 <= value < 2**BITS:
        raise ValueError(f"value must be in [0, 2^{BITS})")
    commitment = commit(value, blinding)
    # Bit blindings: random, except the last, chosen so that sum(2^i * r_i) = blinding (mod L).
    blindings = [curve.random_scalar() for _ in range(BITS - 1)]
    partial = sum(r << i for i, r in enumerate(blindings)) % curve.L
    blindings.append((blinding - partial) * pow(2 ** (BITS - 1), -1, curve.L) % curve.L)

    bits: list[BitProof] = []
    for i, r in enumerate(blindings):
        bit = (value >> i) & 1
        ci = commit(bit, r)
        y = (ci, curve.sub(ci, curve.G))  # y[bit] = r*H: the branch we can really prove
        k = curve.random_scalar()
        e_fake, s_fake = curve.random_scalar(), curve.random_scalar()
        a = [curve.IDENTITY, curve.IDENTITY]
        a[bit] = curve.mul(k, curve.H)                                                     # real branch
        a[1 - bit] = curve.sub(curve.mul(s_fake, curve.H), curve.mul(e_fake, y[1 - bit]))  # simulated
        e = _challenge(commitment, i, ci, a[0], a[1])
        e_real = (e - e_fake) % curve.L
        s_real = (k + e_real * r) % curve.L
        if bit == 0:
            bits.append(BitProof(ci, e_real, e_fake, s_real, s_fake))
        else:
            bits.append(BitProof(ci, e_fake, e_real, s_fake, s_real))
    return RangeProof(tuple(bits))


def verify_range(commitment: bytes, proof: RangeProof) -> bool:
    """True if `proof` shows that `commitment` hides a value in [0, 2^BITS)."""
    if len(proof.bits) != BITS:
        return False
    try:
        for i, b in enumerate(proof.bits):
            ci = curve.point(b.commitment)
            a0 = curve.sub(curve.mul(b.s0, curve.H), curve.mul(b.e0, ci))
            a1 = curve.sub(curve.mul(b.s1, curve.H), curve.mul(b.e1, curve.sub(ci, curve.G)))
            if (b.e0 + b.e1) % curve.L != _challenge(commitment, i, ci, a0, a1):
                return False
        total = curve.IDENTITY
        for b in reversed(proof.bits):  # Horner's rule: total = sum(2^i * C_i)
            total = curve.add(curve.mul(2, total), b.commitment)
        return total == commitment
    except curve.InvalidPoint:
        return False

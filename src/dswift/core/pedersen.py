"""Pedersen commitments on edwards25519: sealed numbers that can still be added.

commit(v, r) = v*G + r*H, with r random.
  Hiding:   C reveals nothing about v, because r is random.
  Binding:  opening C to a different value would require knowing log_G(H), which nobody does
            (H comes from hashing a public label onto the curve).
  Additive: commit(a, r) + commit(b, s) = commit(a + b, r + s), so sums can be checked unopened.
"""
from dswift.core import curve

VALUE_LIMIT = 2**64  # committed values (balances, totals) are uint64 amounts


def commit(value: int, blinding: int) -> bytes:
    """value*G + blinding*H. Values are taken mod L, so a negative value becomes a huge one."""
    return curve.add(curve.mul_base(value), curve.mul(blinding, curve.H))
